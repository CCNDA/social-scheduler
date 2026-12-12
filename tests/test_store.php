<?php
declare(strict_types=1);

/**
 * W2 automated tests: SQLite WAL store, paragraph normalization, IG 2,200-char & image guardrails,
 * channel enablement checks, weekly/list calendar filtering, post-approval downgrade (`edit_after_approve`),
 * image orphan tracking, and immutable audit triggers.
 */

require_once dirname(__DIR__) . '/lib/config.php';
require_once dirname(__DIR__) . '/lib/auth.php';
require_once dirname(__DIR__) . '/lib/media.php';
require_once dirname(__DIR__) . '/lib/store.php';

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

$tmpState = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_store_' . bin2hex(random_bytes(5));
mkdir($tmpState, 0750, true);
putenv("SOCIAL_STATE_DIR={$tmpState}");
putenv('SOCIAL_CONFIG_DIR');
putenv('MEDIA_STORAGE_DRIVER=local');

try {
    $config = social_load_config();
    $pdo = social_open_db($config);

    // Verify WAL & foreign_keys pragmas
    $jm = strtolower((string) $pdo->query('PRAGMA journal_mode;')->fetchColumn());
    $fk = (int) $pdo->query('PRAGMA foreign_keys;')->fetchColumn();
    assert_true($jm === 'wal', "Expected WAL journal_mode, got {$jm}");
    assert_true($fk === 1, 'Expected foreign_keys=ON');

    $editor = social_resolve_user($config, [
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ]);
    $approver = social_resolve_user($config, [
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ]);
    assert_true($editor['role'] === 'editor', 'Editor role resolved');
    assert_true($approver['role'] === 'approver', 'Approver role resolved');

    // 1. Paragraph blank-line normalization
    $norm = social_normalize_body("  第一段結尾   \r\n\r\n\r\n\r\n第二段內容\t \n\n第三段  ");
    assert_true($norm === "第一段結尾\n\n第二段內容\n\n第三段", 'Paragraph blank lines preserved and normalized');

    // 2. Reject IG target on channel with ig_enabled=false (`events` in channels.example.json)
    $igDisabledBlocked = false;
    try {
        social_create_post($pdo, $config, $editor, [
            'title' => '測試無IG粉專',
            'body' => '測試文案',
            'is_routine' => 1,
            'routine_category' => 'event_digest',
            'scheduled_at' => '2026-12-10 19:00',
            'image_object_key' => 'social/20261208-aaaaaaaaaaaa.jpg',
            'image_public_url' => 'https://media.example.org/social/20261208-aaaaaaaaaaaa.jpg',
            'targets' => ['events:ig'],
        ]);
    } catch (SocialValidationException $e) {
        $igDisabledBlocked = str_contains($e->getMessage(), '未綁定 Instagram');
    }
    assert_true($igDisabledBlocked, 'Channel with ig_enabled=false must reject platform=ig');

    // 3. Reject IG target without image
    $igNoImgBlocked = false;
    try {
        social_create_post($pdo, $config, $editor, [
            'title' => 'IG無圖測試',
            'body' => '測試文案',
            'is_routine' => 1,
            'routine_category' => 'event_digest',
            'scheduled_at' => '2026-12-10 19:00',
            'targets' => ['main:ig'],
        ]);
    } catch (SocialValidationException $e) {
        $igNoImgBlocked = str_contains($e->getMessage(), '必須先上傳一張圖片');
    }
    assert_true($igNoImgBlocked, 'IG target without image must be rejected');

    // 4. IG effective copy 2,200-char limit (Unicode mb_strlen)
    $longBody = str_repeat('網', 2201);
    $igLongBlocked = false;
    try {
        social_create_post($pdo, $config, $editor, [
            'title' => 'IG超長測試',
            'body' => $longBody,
            'is_routine' => 1,
            'routine_category' => 'event_digest',
            'scheduled_at' => '2026-12-10 19:00',
            'image_object_key' => 'social/20261208-aaaaaaaaaaaa.jpg',
            'image_public_url' => 'https://media.example.org/social/20261208-aaaaaaaaaaaa.jpg',
            'targets' => ['main:fb', 'main:ig'],
        ]);
    } catch (SocialValidationException $e) {
        $igLongBlocked = str_contains($e->getMessage(), '2,200');
    }
    assert_true($igLongBlocked, 'IG effective copy > 2200 Unicode chars must be blocked');

    // Same 2,201-char FB body passes when concise ig_body_override is provided
    $resOverride = social_create_post($pdo, $config, $editor, [
        'title' => '長文搭配IG精簡文案',
        'body' => $longBody,
        'ig_body_override' => '這是精簡版 IG 文案。',
        'link_url' => 'https://example.org/post/1',
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-10 19:00',
        'image_object_key' => 'social/20261208-111111111111.jpg',
        'image_public_url' => 'https://media.example.org/social/20261208-111111111111.jpg',
        'targets' => ['main:fb', 'main:ig'],
    ]);
    $post1 = $resOverride['post'];
    assert_true($post1['id'] > 0 && $post1['status'] === 'draft', 'Post with valid IG override saved as draft');
    assert_true(count($post1['targets']) === 2, 'Two targets persisted with idempotency keys');

    // 5. Reject non-https link_url
    $badLinkBlocked = false;
    try {
        social_create_post($pdo, $config, $editor, [
            'title' => '不安全連結測試',
            'body' => '測試文案',
            'link_url' => 'http://example.org/insecure',
            'is_routine' => 0,
            'scheduled_at' => '2026-12-11 09:00',
            'targets' => ['events:fb'],
        ]);
    } catch (SocialValidationException $e) {
        $badLinkBlocked = str_contains($e->getMessage(), 'https://');
    }
    assert_true($badLinkBlocked, 'Non-https link_url must be rejected');

    // 6. Weekly calendar query vs full list query
    $res2 = social_create_post($pdo, $config, $editor, [
        'title' => '下週活動預告',
        'body' => "第一段\r\n\r\n\r\n第二段",
        'is_routine' => 0,
        'scheduled_at' => '2026-12-16 12:00',
        'targets' => ['events:fb'],
    ]);
    $post2 = $res2['post'];
    assert_true($post2['body'] === "第一段\n\n第二段", 'Stored body normalized paragraph spacing');

    $week1Posts = social_list_posts($pdo, ['week_start' => '2026-12-07', 'week_end' => '2026-12-13']);
    assert_true(count($week1Posts) === 1 && $week1Posts[0]['id'] === $post1['id'], 'Weekly calendar filter returns only posts in that week');
    $allPosts = social_list_posts($pdo);
    assert_true(count($allPosts) === 2, 'Full list query returns all posts');

    // 7. Post-approval modification guardrail (`scheduled` content edit -> forced `draft` + `edit_after_approve`, image preserved)
    $pdo->prepare(
        "UPDATE social_posts SET status='scheduled', approved_by='approver@example.org', approved_at='2026-12-08T20:00:00+08:00', approval_type='approver' WHERE id=:id"
    )->execute([':id' => $post1['id']]);

    // 7a. Editor changing ONLY time on approver-approved post -> forced draft + edit_after_approve
    $resTimeByEd = social_update_post($pdo, $config, $editor, $post1['id'], [
        'title' => $post1['title'],
        'body' => $post1['body'],
        'ig_body_override' => $post1['ig_body_override'],
        'link_url' => $post1['link_url'],
        'image_object_key' => $post1['image_object_key'],
        'image_public_url' => $post1['image_public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-10 21:00',
        'targets' => ['main:fb', 'main:ig'],
    ]);
    assert_true($resTimeByEd['post']['status'] === 'draft', 'Editor rescheduling approver-approved post downgrades to draft');
    assert_true($resTimeByEd['post']['approved_by'] === '', 'approved_by cleared on downgrade');
    assert_true($resTimeByEd['orphaned_image_key'] === '', 'Unchanged image preserved on downgrade');

    // 7b. Approver rescheduling approved post -> stays scheduled + logs reschedule
    $pdo->prepare(
        "UPDATE social_posts SET status='scheduled', approved_by='approver@example.org', approved_at='2026-12-08T20:10:00+08:00', approval_type='approver' WHERE id=:id"
    )->execute([':id' => $post1['id']]);
    $resTimeByApp = social_update_post($pdo, $config, $approver, $post1['id'], [
        'title' => $post1['title'],
        'body' => $post1['body'],
        'ig_body_override' => $post1['ig_body_override'],
        'link_url' => $post1['link_url'],
        'image_object_key' => $post1['image_object_key'],
        'image_public_url' => $post1['image_public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-11 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ]);
    assert_true($resTimeByApp['post']['status'] === 'scheduled', 'Approver pure reschedule preserves scheduled status');
    assert_true($resTimeByApp['post']['audit_logs'][0]['action'] === 'reschedule', 'Audit log records reschedule');

    // 7c. Replacing image reports orphaned_image_key when unreferenced, and forces draft on scheduled post
    $resImgSwap = social_update_post($pdo, $config, $approver, $post1['id'], [
        'title' => $post1['title'],
        'body' => $post1['body'],
        'ig_body_override' => $post1['ig_body_override'],
        'link_url' => $post1['link_url'],
        'image_object_key' => 'social/20261208-222222222222.jpg',
        'image_public_url' => 'https://media.example.org/social/20261208-222222222222.jpg',
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-11 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ]);
    assert_true($resImgSwap['post']['status'] === 'draft', 'Content/image edit on scheduled post forces draft');
    assert_true($resImgSwap['orphaned_image_key'] === 'social/20261208-111111111111.jpg', 'Replaced unreferenced image key flagged for cleanup');
    assert_true($resImgSwap['post']['audit_logs'][0]['action'] === 'edit_after_approve', 'Audit log records edit_after_approve');

    // 8. Locked status (`published`) rejects edits with SocialConflictException
    $pdo->prepare("UPDATE social_posts SET status='published' WHERE id=:id")->execute([':id' => $post2['id']]);
    $conflictBlocked = false;
    try {
        social_update_post($pdo, $config, $approver, $post2['id'], [
            'title' => '嘗試修改已發布貼文',
            'body' => '新文案',
            'is_routine' => 0,
            'scheduled_at' => '2026-12-16 12:00',
            'targets' => ['events:fb'],
        ]);
    } catch (SocialConflictException) {
        $conflictBlocked = true;
    }
    assert_true($conflictBlocked, 'Editing a published post must throw SocialConflictException (409)');

    // 9. Database-level immutability triggers remain active on social_audit_logs
    $tamperBlocked = false;
    try {
        $pdo->exec("DELETE FROM social_audit_logs WHERE id = 1");
    } catch (PDOException $e) {
        $tamperBlocked = str_contains($e->getMessage(), 'DELETE forbidden');
    }
    assert_true($tamperBlocked, 'DELETE on social_audit_logs must be blocked by SQLite trigger');

    echo "OK: SQLite store, guardrails, calendar queries, post-approval downgrade, and audit immutability verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_STATE_DIR');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpState);
}
