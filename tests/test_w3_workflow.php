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
        social_reject_post($pdo, $config, $approver, $pNon['id'], '   ', (string) $subRes['post']['updated_at']);
    } catch (SocialValidationException) {
        $emptyRejBlocked = true;
    }
    assert_true($emptyRejBlocked, 'Rejecting without reason must throw SocialValidationException');

    // Reject with missing/stale expected_updated_at MUST fail (409)
    $staleRejBlocked = false;
    try {
        social_reject_post($pdo, $config, $approver, $pNon['id'], '理由', '2000-01-01T00:00:00.000000+08:00');
    } catch (SocialConflictException) {
        $staleRejBlocked = true;
    }
    assert_true($staleRejBlocked, 'Rejecting with stale expected_updated_at must throw SocialConflictException');

    // Reject with reason returns to draft and preserves image
    $rejRes = social_reject_post($pdo, $config, $approver, $pNon['id'], '請補充活動報名截止日期', (string) $subRes['post']['updated_at']);
    assert_true($rejRes['post']['status'] === 'draft', 'Rejected post returns to draft');
    assert_true($rejRes['post']['rejected_reason'] === '請補充活動報名截止日期', 'Rejection reason recorded');
    assert_true($rejRes['post']['image_object_key'] === $img1['object_key'] && is_file($img1Path), 'Image preserved on reject');

    // 1b. Submit -> editor edits body (returns to draft) -> approver tries to approve with stale submitted updated_at -> MUST 409 & stay draft!
    $subBeforeEdit = social_submit_post($pdo, $config, $editor, $pNon['id']);
    $staleApproveVer = (string) $subBeforeEdit['post']['updated_at'];
    $editedMidReview = social_update_post($pdo, $config, $editor, $pNon['id'], [
        'title' => '年度重要合作公告',
        'body' => '送審後偷改的新內文（主管沒看過）。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 0,
        'scheduled_at' => '2026-12-15 19:00',
        'targets' => ['main:fb', 'main:ig'],
        'expected_updated_at' => $staleApproveVer,
    ]);
    assert_true($editedMidReview['post']['status'] === 'draft', 'Editing pending_approval post returns to draft');

    $staleApproveBlocked = false;
    try {
        social_approve_post($pdo, $config, $approver, $pNon['id'], $staleApproveVer);
    } catch (SocialConflictException $e) {
        $staleApproveBlocked = str_contains($e->getMessage(), '內容已變更');
    }
    assert_true($staleApproveBlocked, 'Approving with stale expected_updated_at after mid-review edit must throw SocialConflictException');

    // Also verify HTTP API approve_post returns 409 on stale version & missing version, and post stays draft!
    $csrf = social_csrf_token();
    $apiStaleApp = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $pNon['id'],
        'expected_updated_at' => $staleApproveVer,
    ]));
    assert_true($apiStaleApp['status'] === 409, 'API approve_post with stale expected_updated_at must return 409');

    $apiMissingApp = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $pNon['id'],
    ]));
    assert_true($apiMissingApp['status'] === 409, 'API approve_post without expected_updated_at must return 409');

    $afterStaleApp = social_get_post($pdo, $pNon['id']);
    assert_true($afterStaleApp !== null && $afterStaleApp['status'] === 'draft' && $afterStaleApp['approved_by'] === '', 'Post remains draft and unapproved after stale 409 conflict');

    // Resubmit & approve by approver with latest expected_updated_at
    $resubRes = social_submit_post($pdo, $config, $editor, $pNon['id']);
    $appRes = social_approve_post($pdo, $config, $approver, $pNon['id'], (string) $resubRes['post']['updated_at']);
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

    $selfRes = social_approve_post($pdo, $config, $editor, $pRout['id'], (string) $pRout['updated_at']);
    assert_true($selfRes['post']['status'] === 'scheduled' && $selfRes['post']['approval_type'] === 'self_routine', 'Editor self-approves routine post');

    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $futureResched1 = (new DateTimeImmutable('+3 days', $tz))->format('Y-m-d') . ' 21:00';
    $futureResched2 = (new DateTimeImmutable('+5 days', $tz))->format('Y-m-d') . ' 19:30';
    $pastHour = (new DateTimeImmutable('-1 hour', $tz))->format('Y-m-d H:i');
    $currentMin = (new DateTimeImmutable('now', $tz))->format('Y-m-d H:i');

    // Past & current-minute reschedule MUST fail (400 validation) without mutating post (for both approver and editor)
    $origAppUpdated = (string) $appRes['post']['updated_at'];
    $origAppSched = (string) $appRes['post']['scheduled_at'];
    foreach (['2026-12-01 09:00', $pastHour, $currentMin] as $badTime) {
        $approverPastBlocked = false;
        try {
            social_reschedule_post($pdo, $config, $approver, $pNon['id'], $badTime, $origAppUpdated);
        } catch (SocialValidationException $e) {
            $approverPastBlocked = str_contains($e->getMessage(), '不可早於或等於現在');
        }
        assert_true($approverPastBlocked, "Approver rescheduling to past/current time ({$badTime}) must throw SocialValidationException");

        $editorPastBlocked = false;
        try {
            social_reschedule_post($pdo, $config, $editor, $pNon['id'], $badTime, $origAppUpdated);
        } catch (SocialValidationException $e) {
            $editorPastBlocked = str_contains($e->getMessage(), '不可早於或等於現在');
        }
        assert_true($editorPastBlocked, "Editor rescheduling to past/current time ({$badTime}) must throw SocialValidationException");
    }
    $afterPastCheck = social_get_post($pdo, $pNon['id']);
    assert_true(
        $afterPastCheck !== null
        && $afterPastCheck['status'] === 'scheduled'
        && $afterPastCheck['scheduled_at'] === $origAppSched
        && $afterPastCheck['updated_at'] === $origAppUpdated,
        'Rejected past-time reschedule must not modify status, scheduled_at, or updated_at'
    );

    // Approver CAN reschedule to a future time cleanly
    $approverFutureRes = social_reschedule_post($pdo, $config, $approver, $pNon['id'], $futureResched2, $origAppUpdated);
    assert_true(
        $approverFutureRes['post']['status'] === 'scheduled' && str_contains($approverFutureRes['post']['scheduled_at'], '19:30:00'),
        'Approver rescheduling to future time succeeds and preserves scheduled status'
    );
    $appRes = $approverFutureRes;

    // Stale reschedule MUST fail (409)
    $staleReschedBlocked = false;
    try {
        social_reschedule_post($pdo, $config, $editor, $pRout['id'], $futureResched1, (string) $pRout['updated_at']);
    } catch (SocialConflictException) {
        $staleReschedBlocked = true;
    }
    assert_true($staleReschedBlocked, 'Rescheduling with stale expected_updated_at must throw SocialConflictException');

    // Editor CAN directly reschedule self_routine post to a future time without downgrade
    $reschedSelf = social_reschedule_post($pdo, $config, $editor, $pRout['id'], $futureResched1, (string) $selfRes['post']['updated_at']);
    assert_true($reschedSelf['post']['status'] === 'scheduled' && str_contains($reschedSelf['post']['scheduled_at'], '21:00:00'), 'Editor direct reschedule on self_routine keeps scheduled');

    // Audit filter by approval_type=self_routine & routine_category
    $selfLogs = social_list_audit_logs($pdo, ['approval_type' => 'self_routine', 'routine_category' => 'reading_group']);
    assert_true(count($selfLogs) >= 2 && $selfLogs[0]['routine_category'] === 'reading_group', 'Audit log filter returns self_routine rows with routine_category');

    // 3. Dispatching mutex: cancel MUST fail with 409 when any target is `dispatching`
    $pdo->prepare("UPDATE social_post_targets SET target_status='dispatching' WHERE post_id=:id AND platform='fb'")->execute([':id' => $pRout['id']]);
    $cancelBlocked = false;
    try {
        social_cancel_post($pdo, $config, $editor, $pRout['id'], '', (string) $reschedSelf['post']['updated_at']);
    } catch (SocialConflictException) {
        $cancelBlocked = true;
    }
    assert_true($cancelBlocked, 'Cancelling a post with dispatching target must fail with 409 Conflict');

    // Release lock -> stale cancel MUST fail (409), valid expected_updated_at succeeds and flags unreferenced image for cleanup
    $pdo->prepare("UPDATE social_post_targets SET target_status='pending' WHERE post_id=:id")->execute([':id' => $pRout['id']]);
    $staleCancelBlocked = false;
    try {
        social_cancel_post($pdo, $config, $editor, $pRout['id'], '舊版取消', (string) $selfRes['post']['updated_at']);
    } catch (SocialConflictException) {
        $staleCancelBlocked = true;
    }
    assert_true($staleCancelBlocked, 'Cancelling with stale expected_updated_at must throw SocialConflictException');

    $cancelRes = social_cancel_post($pdo, $config, $editor, $pRout['id'], '活動改期', (string) $reschedSelf['post']['updated_at']);
    assert_true($cancelRes['post']['status'] === 'cancelled', 'Post cancelled cleanly');
    assert_true($cancelRes['orphaned_image_key'] === $img2['object_key'], 'Unreferenced image flagged for cleanup on cancel');
    assert_true(social_delete_stored_image($config, $cancelRes['orphaned_image_key']) && !is_file($img2Path), 'Orphaned image deleted from storage');

    // 4. Partial failed selective retry: ONLY failed target reset to pending; published target untouched!
    $pdo->prepare("UPDATE social_posts SET status='partial_failed' WHERE id=:id")->execute([':id' => $pNon['id']]);
    $pdo->prepare("UPDATE social_post_targets SET target_status='published', remote_post_id='fb_123' WHERE post_id=:id AND platform='fb'")->execute([':id' => $pNon['id']]);
    $pdo->prepare("UPDATE social_post_targets SET target_status='failed', attempt_count=2, error_code='500', error_message='timeout' WHERE post_id=:id AND platform='ig'")->execute([':id' => $pNon['id']]);

    $staleRetryBlocked = false;
    try {
        social_retry_post($pdo, $config, $approver, $pNon['id'], '2000-01-01T00:00:00.000000+08:00');
    } catch (SocialConflictException) {
        $staleRetryBlocked = true;
    }
    assert_true($staleRetryBlocked, 'Retrying with stale expected_updated_at must throw SocialConflictException');

    $retryRes = social_retry_post($pdo, $config, $approver, $pNon['id'], (string) $appRes['post']['updated_at']);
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
    $tgCfg['notifier'] = ['driver' => 'telegram', 'target' => '123456:FAKE_TOKEN_VALUE_HERE|100000001'];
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

    // 7. Previously rejected post converted to routine MUST NOT be self-approved by editor (Bear Boss 2026-12-25 seq 116)
    $pRejToRout = social_create_post($pdo, $config, $editor, [
        'title' => '退回後改例行防繞過測試',
        'body' => '先以非例行送審，退回後改例行，確認編輯仍不能自核。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 0,
        'scheduled_at' => '2026-12-26 19:00',
        'targets' => ['main:fb'],
    ])['post'];
    $subRej = social_submit_post($pdo, $config, $editor, $pRejToRout['id'])['post'];
    $afterRej = social_reject_post($pdo, $config, $approver, $pRejToRout['id'], '措辭需調整，請重改後再送審', (string) $subRej['updated_at'])['post'];
    assert_true($afterRej['status'] === 'draft' && !empty($afterRej['was_rejected']), 'Rejected post reports was_rejected=true');

    // Editor converts the rejected draft into a routine post
    $converted = social_update_post($pdo, $config, $editor, $pRejToRout['id'], [
        'title' => '退回後改例行防繞過測試',
        'body' => '修改內容並改成例行類別，測試編輯自核應被擋。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-26 19:00',
        'targets' => ['main:fb'],
        'expected_updated_at' => (string) $afterRej['updated_at'],
    ])['post'];
    assert_true($converted['status'] === 'draft' && $converted['is_routine'] === 1 && !empty($converted['was_rejected']), 'Converted post is routine draft with was_rejected=true');

    // Editor direct store approve_self MUST fail with SocialAuthException and exact message
    $selfAfterRejBlocked = false;
    try {
        social_approve_post($pdo, $config, $editor, $pRejToRout['id'], (string) $converted['updated_at']);
    } catch (SocialAuthException $e) {
        $selfAfterRejBlocked = str_contains($e->getMessage(), '此篇曾被退回，須由主管核可');
    }
    assert_true($selfAfterRejBlocked, 'Editor self-approving previously rejected post converted to routine must throw SocialAuthException');

    // HTTP API approve_post by editor MUST return 403 with exact message
    $apiRejSelf = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $pRejToRout['id'],
        'expected_updated_at' => (string) $converted['updated_at'],
    ]));
    assert_true($apiRejSelf['status'] === 403 && str_contains((string) ($apiRejSelf['body']['error'] ?? ''), '此篇曾被退回，須由主管核可'), 'API approve_post must return 403 for rejected post converted to routine');

    // Verify check does NOT rely on rejected_reason (re-submit clears rejected_reason, then edit returns to draft with rejected_reason='')
    $resubCleared = social_submit_post($pdo, $config, $editor, $pRejToRout['id'])['post'];
    assert_true($resubCleared['rejected_reason'] === '', 'Resubmit clears rejected_reason');
    $backToDraftCleared = social_update_post($pdo, $config, $editor, $pRejToRout['id'], [
        'title' => '退回後改例行防繞過測試（清理由後）',
        'body' => '確認即使 rejected_reason 已清空，仍依稽核紀錄擋編輯自核。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-26 19:00',
        'targets' => ['main:fb'],
        'expected_updated_at' => (string) $resubCleared['updated_at'],
    ])['post'];
    assert_true($backToDraftCleared['rejected_reason'] === '' && !empty($backToDraftCleared['was_rejected']), 'was_rejected stays true even after rejected_reason is cleared');
    $apiClearedSelf = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $pRejToRout['id'],
        'expected_updated_at' => (string) $backToDraftCleared['updated_at'],
    ]));
    assert_true($apiClearedSelf['status'] === 403 && str_contains((string) ($apiClearedSelf['body']['error'] ?? ''), '此篇曾被退回，須由主管核可'), 'API approve_post still returns 403 even after rejected_reason cleared');

    // Approver CAN still approve the rejected-then-routine post normally
    $resubFinal = social_submit_post($pdo, $config, $editor, $pRejToRout['id'])['post'];
    $approverOk = social_approve_post($pdo, $config, $approver, $pRejToRout['id'], (string) $resubFinal['updated_at'])['post'];
    assert_true($approverOk['status'] === 'scheduled' && $approverOk['approval_type'] === 'approver', 'Approver can still approve rejected post converted to routine');

    // Never-rejected routine draft CAN still be self-approved by editor
    $pCleanRoutine = social_create_post($pdo, $config, $editor, [
        'title' => '從未退回的例行草稿',
        'body' => '確認從未退回的例行貼文編輯仍可自核。',
        'image_object_key' => $img1['object_key'],
        'image_public_url' => $img1['public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-27 19:00',
        'targets' => ['main:fb'],
    ])['post'];
    assert_true(empty($pCleanRoutine['was_rejected']), 'Never-rejected routine draft has was_rejected=false');
    $cleanSelfOk = social_approve_post($pdo, $config, $editor, $pCleanRoutine['id'], (string) $pCleanRoutine['updated_at'])['post'];
    assert_true($cleanSelfOk['status'] === 'scheduled' && $cleanSelfOk['approval_type'] === 'self_routine', 'Never-rejected routine draft can still be self-approved by editor');

    // 8. social_retry_post MUST refuse/skip failed targets that already recorded remote_post_id (prevents duplicate publish)
    $pdo->prepare("UPDATE social_posts SET status = 'failed' WHERE id = :id")->execute([':id' => $cleanSelfOk['id']]);
    $pdo->prepare("UPDATE social_post_targets SET target_status = 'failed', remote_post_id = 'fb_already_999', error_code = 'INTERNAL' WHERE post_id = :id")
        ->execute([':id' => $cleanSelfOk['id']]);
    $pSentFailed = social_get_post($pdo, $cleanSelfOk['id']);
    $retrySentBlocked = false;
    try {
        social_retry_post($pdo, $config, $editor, $cleanSelfOk['id'], (string) $pSentFailed['updated_at']);
    } catch (SocialConflictException $e) {
        $retrySentBlocked = str_contains($e->getMessage(), 'remote_post_id');
    }
    assert_true($retrySentBlocked, 'social_retry_post must refuse retrying failed targets that already have remote_post_id');

    echo "OK: W3 approval workflow, reject guard, reschedule, cancel+cleanup, selective retry, notifier contract, and audit immutability verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_STATE_DIR');
    putenv('APP_BASE_URL');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
