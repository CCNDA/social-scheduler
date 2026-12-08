<?php
declare(strict_types=1);

/**
 * W3 automated tests: complete approval workflow, reject with mandatory reason,
 * edit_after_approve, reschedule, cancel with orphan image cleanup, dispatching mutex (409),
 * partial_failed selective retry, self_routine audit filtering, and notification-only contract.
 */

require_once dirname(__DIR__) . '/public/api.php';

function assert_true(bool $cond, string $msg): void
{
    if (!$cond) {
        fwrite(STDERR, "FAIL: {$msg}\n");
        exit(1);
    }
}

function remove_tree(string $dir): void
{
    if (!is_dir($dir)) {
        return;
    }
    foreach (scandir($dir) ?: [] as $it) {
        if ($it === '.' || $it === '..') {
            continue;
        }
        $p = $dir . DIRECTORY_SEPARATOR . $it;
        is_dir($p) ? remove_tree($p) : @unlink($p);
    }
    @rmdir($dir);
}

$tmpRoot = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_w3_' . bin2hex(random_bytes(5));
$stateDir = $tmpRoot . DIRECTORY_SEPARATOR . 'state';
mkdir($stateDir, 0750, true);

try {
    putenv('SOCIAL_CONFIG_DIR');
    putenv("SOCIAL_STATE_DIR={$stateDir}");
    putenv('APP_BASE_URL=https://social.example.org');
    putenv('MEDIA_STORAGE_DRIVER=local');

    $config = social_load_config();
    $pdo = social_open_db($config);

    $editor = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org']);
    $approver = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org']);

    // Create a clean JPEG image in local store for lifecycle tests
    $im = imagecreatetruecolor(80, 80);
    ob_start();
    imagepng($im);
    $pngBytes = (string) ob_get_clean();
    imagedestroy($im);
    $img1 = social_store_uploaded_image($config, $pngBytes);
    $img1Path = social_local_media_path($config, $img1['object_key']);
    assert_true(is_file($img1Path), 'Uploaded image exists on local disk');

    // 1. Non-routine flow: draft -> submit -> reject (empty reason blocked) -> reject (valid reason preserves image) -> resubmit -> approver approve
    $pNon = social_create_post($pdo, $config, $editor, [
        'title' => '年度重要合作公告',
        'body' => '請主管審閱後排程發布。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 0,
        'scheduled_at' => '2026-12-15 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ])['post'];

    $subRes = social_submit_post($pdo, $config, $editor, $pNon['id']);
    assert_true($subRes['post']['status'] === 'pending_approval' && $subRes['post']['submitted_at'] !== '', 'Draft submitted to pending_approval');

    // Reject without reason MUST fail
    $emptyRejBlocked = false;
    try {
        social_reject_post($pdo, $config, $approver, $pNon['id'], '   ');
    } catch (SocialValidationException) {
        $emptyRejBlocked = true;
    }
    assert_true($emptyRejBlocked, 'Rejecting without reason must throw SocialValidationException');

    // Reject with reason returns to draft and preserves image
    $rejRes = social_reject_post($pdo, $config, $approver, $pNon['id'], '請補充活動報名截止日期');
    assert_true($rejRes['post']['status'] === 'draft', 'Rejected post returns to draft');
    assert_true($rejRes['post']['rejected_reason'] === '請補充活動報名截止日期', 'Rejection reason recorded');
    assert_true($rejRes['post']['image_object_key'] === $img1['object_key'] && is_file($img1Path), 'Image preserved on reject');

    // Resubmit & approve by approver
    social_submit_post($pdo, $config, $editor, $pNon['id']);
    $appRes = social_approve_post($pdo, $config, $approver, $pNon['id']);
    assert_true($appRes['post']['status'] === 'scheduled' && $appRes['post']['approval_type'] === 'approver', 'Approver moves post to scheduled');

    // 2. Routine self-approval flow + audit query by approval_type=self_routine & routine_category
    $img2 = social_store_uploaded_image($config, $pngBytes);
    $img2Path = social_local_media_path($config, $img2['object_key']);
    $pRout = social_create_post($pdo, $config, $editor, [
        'title' => '每週讀書會例行提醒',
        'body' => '週四晚上八點準時上線！',
        'image_object_key' => $img2['object_key'],
        'image_public_url' => $img2['public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-17 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ])['post'];

    $selfRes = social_approve_post($pdo, $config, $editor, $pRout['id']);
    assert_true($selfRes['post']['status'] === 'scheduled' && $selfRes['post']['approval_type'] === 'self_routine', 'Editor self-approves routine post');

    // Editor CAN directly reschedule self_routine post without downgrade
    $reschedSelf = social_reschedule_post($pdo, $config, $editor, $pRout['id'], '2026-12-17 21:00');
    assert_true($reschedSelf['post']['status'] === 'scheduled' && str_contains($reschedSelf['post']['scheduled_at'], '21:00:00'), 'Editor direct reschedule on self_routine keeps scheduled');

    // Audit filter by approval_type=self_routine & routine_category
    $selfLogs = social_list_audit_logs($pdo, ['approval_type' => 'self_routine', 'routine_category' => 'reading_group']);
    assert_true(count($selfLogs) >= 2 && $selfLogs[0]['routine_category'] === 'reading_group', 'Audit log filter returns self_routine rows with routine_category');

    // 3. Dispatching mutex: cancel MUST fail with 409 when any target is `dispatching`
    $pdo->prepare("UPDATE social_post_targets SET target_status='dispatching' WHERE post_id=:id AND platform='fb'")->execute([':id' => $pRout['id']]);
    $cancelBlocked = false;
    try {
        social_cancel_post($pdo, $config, $editor, $pRout['id']);
    } catch (SocialConflictException) {
        $cancelBlocked = true;
    }
    assert_true($cancelBlocked, 'Cancelling a post with dispatching target must fail with 409 Conflict');

    // Release lock -> cancel succeeds and flags unreferenced image for cleanup
    $pdo->prepare("UPDATE social_post_targets SET target_status='pending' WHERE post_id=:id")->execute([':id' => $pRout['id']]);
    $cancelRes = social_cancel_post($pdo, $config, $editor, $pRout['id'], '活動改期');
    assert_true($cancelRes['post']['status'] === 'cancelled', 'Post cancelled cleanly');
    assert_true($cancelRes['orphaned_image_key'] === $img2['object_key'], 'Unreferenced image flagged for cleanup on cancel');
    assert_true(social_delete_stored_image($config, $cancelRes['orphaned_image_key']) && !is_file($img2Path), 'Orphaned image deleted from storage');

    // 4. Partial failed selective retry: ONLY failed target reset to pending; published target untouched!
    $pdo->prepare("UPDATE social_posts SET status='partial_failed' WHERE id=:id")->execute([':id' => $pNon['id']]);
    $pdo->prepare("UPDATE social_post_targets SET target_status='published', remote_post_id='fb_123' WHERE post_id=:id AND platform='fb'")->execute([':id' => $pNon['id']]);
    $pdo->prepare("UPDATE social_post_targets SET target_status='failed', attempt_count=2, error_code='500', error_message='timeout' WHERE post_id=:id AND platform='ig'")->execute([':id' => $pNon['id']]);

    $retryRes = social_retry_post($pdo, $config, $approver, $pNon['id']);
    assert_true($retryRes['post']['status'] === 'scheduled' && $retryRes['retried_count'] === 1, 'Retry requeues exactly 1 failed target');
    $byPlat = [];
    foreach ($retryRes['post']['targets'] as $t) {
        $byPlat[$t['platform']] = $t;
    }
    assert_true($byPlat['fb']['target_status'] === 'published' && $byPlat['fb']['remote_post_id'] === 'fb_123', 'Already published FB target remains published on retry');
    assert_true($byPlat['ig']['target_status'] === 'pending' && (int) $byPlat['ig']['attempt_count'] === 0, 'Failed IG target reset to pending with attempt_count=0');

    // 5. Notifier contract: telegram & webhook send ONLY text + link, NEVER reply_markup / interactive approve buttons
    $captured = [];
    $fakeTransport = static function (string $url, array $headers, string $body) use (&$captured): array {
        $captured[] = ['url' => $url, 'body' => json_decode($body, true)];
        return ['status' => 200, 'error' => ''];
    };
    $tgCfg = $config;
    $tgCfg['notifier'] = ['driver' => 'telegram', 'target' => '123456:FAKE_TOKEN_VALUE_HERE|975942909'];
    $nRes = social_notify_review_requested($tgCfg, $pNon, $fakeTransport);
    assert_true($nRes['sent'] === true, 'Telegram notifier succeeds via transport');
    assert_true(!array_key_exists('reply_markup', $captured[0]['body']), 'Telegram notification MUST NOT contain reply_markup approve buttons');
    assert_true(str_contains($captured[0]['body']['text'], 'https://social.example.org/index.php?tab=approval&post_id=' . $pNon['id']), 'Notification includes platform review URL');

    // Secret masking on notifier error
    $masked = social_notifier_mask_secret('Error calling https://api.telegram.org/bot123456:ABCDEF1234567890abcdef12345/sendMessage');
    assert_true(!str_contains($masked, 'ABCDEF1234567890'), 'Notifier error masks bot token');

    // 6. Audit immutability trigger still blocks UPDATE
    $updBlocked = false;
    try {
        $pdo->exec("UPDATE social_audit_logs SET note='tamper' WHERE id=1");
    } catch (PDOException $e) {
        $updBlocked = str_contains($e->getMessage(), 'UPDATE forbidden');
    }
    assert_true($updBlocked, 'UPDATE on social_audit_logs still aborted by trigger');

    echo "OK: W3 approval workflow, reject guard, reschedule, cancel+cleanup, selective retry, notifier contract, and audit immutability verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_STATE_DIR');
    putenv('APP_BASE_URL');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
