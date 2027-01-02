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

    // Explicit empty string or whitespace-only ig_body_override falls back to main body and must also be blocked on IG
    foreach (['', "   \n\t  "] as $blankOverride) {
        $igBlankOverrideBlocked = false;
        try {
            social_create_post($pdo, $config, $editor, [
                'title' => 'IG空白覆寫超長測試',
                'body' => $longBody,
                'ig_body_override' => $blankOverride,
                'is_routine' => 1,
                'routine_category' => 'event_digest',
                'scheduled_at' => '2026-12-10 19:00',
                'image_object_key' => 'social/20261208-aaaaaaaaaaaa.jpg',
                'targets' => ['main:fb', 'main:ig'],
            ]);
        } catch (SocialValidationException $e) {
            $igBlankOverrideBlocked = str_contains($e->getMessage(), '2,200');
        }
        assert_true($igBlankOverrideBlocked, 'IG with empty/whitespace ig_body_override and 2201-char body must be blocked');
    }

    // Same 2,201-char FB body passes when concise ig_body_override is provided;
    // spoofed image_public_url is ignored and derived authoritatively on the server.
    $resOverride = social_create_post($pdo, $config, $editor, [
        'title' => '長文搭配IG精簡文案',
        'body' => $longBody,
        'ig_body_override' => '這是精簡版 IG 文案。',
        'link_url' => 'https://example.org/post/1',
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-10 19:00',
        'image_object_key' => 'social/20261208-111111111111.jpg',
        'image_public_url' => 'https://evil.example.net/spoofed.jpg',
        'targets' => ['main:fb', 'main:ig'],
    ]);
    $post1 = $resOverride['post'];
    assert_true($post1['id'] > 0 && $post1['status'] === 'draft', 'Post with valid IG override saved as draft');
    assert_true(
        $post1['image_public_url'] === 'media.php?key=' . rawurlencode('social/20261208-111111111111.jpg'),
        'Server must derive image_public_url from image_object_key and ignore client-supplied URL'
    );
    assert_true(count($post1['targets']) === 2, 'Two targets persisted with idempotency keys');

    // Verify S3 driver server-side image_public_url derivation from MEDIA_PUBLIC_BASE_URL
    $s3Config = $config;
    $s3Config['media']['driver'] = 's3';
    $s3Config['media']['public_base_url'] = 'https://media.example.org';
    $s3Validated = social_validate_post_payload([
        'title' => 'S3 URL 推導測試',
        'body' => '測試文案',
        'is_routine' => 0,
        'scheduled_at' => '2026-12-10 19:00',
        'image_object_key' => 'social/20261208-333333333333.jpg',
        'image_public_url' => 'https://evil.example.net/wrong.jpg',
        'targets' => ['main:fb', 'main:ig'],
    ], $s3Config);
    assert_true(
        $s3Validated['image_public_url'] === 'https://media.example.org/social/20261208-333333333333.jpg',
        'S3 driver must derive image_public_url strictly from MEDIA_PUBLIC_BASE_URL + object_key'
    );

    // Spoofed image_public_url without image_object_key must be cleared and still blocked on IG
    $igSpoofBlocked = false;
    try {
        social_create_post($pdo, $config, $editor, [
            'title' => '偽造圖片網址無鍵值',
            'body' => '測試文案',
            'is_routine' => 0,
            'scheduled_at' => '2026-12-10 19:00',
            'image_object_key' => '',
            'image_public_url' => 'https://evil.example.net/spoofed.jpg',
            'targets' => ['main:ig'],
        ]);
    } catch (SocialValidationException $e) {
        $igSpoofBlocked = str_contains($e->getMessage(), '必須先上傳一張圖片');
    }
    assert_true($igSpoofBlocked, 'Client image_public_url without object_key must be ignored and fail IG check');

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
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $futureEdTime = (new DateTimeImmutable('+3 days', $tz))->format('Y-m-d') . ' 21:00';
    $futureAppTime = (new DateTimeImmutable('+4 days', $tz))->format('Y-m-d') . ' 19:00';
    $pastUpdateTime = (new DateTimeImmutable('-2 hours', $tz))->format('Y-m-d H:i');

    $resTimeByEd = social_update_post($pdo, $config, $editor, $post1['id'], [
        'title' => $post1['title'],
        'body' => $post1['body'],
        'ig_body_override' => $post1['ig_body_override'],
        'link_url' => $post1['link_url'],
        'image_object_key' => $post1['image_object_key'],
        'image_public_url' => $post1['image_public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => $futureEdTime,
        'targets' => ['main:fb', 'main:ig'],
        'expected_updated_at' => $post1['updated_at'],
    ]);
    assert_true($resTimeByEd['post']['status'] === 'draft', 'Editor rescheduling approver-approved post downgrades to draft');
    assert_true($resTimeByEd['post']['approved_by'] === '', 'approved_by cleared on downgrade');
    assert_true($resTimeByEd['orphaned_image_key'] === '', 'Unchanged image preserved on downgrade');

    // 7b. Approver rescheduling approved post -> past time rejected (and DB untouched); future time stays scheduled + logs reschedule
    $pdo->prepare(
        "UPDATE social_posts SET status='scheduled', approved_by='approver@example.org', approved_at='2026-12-08T20:10:00+08:00', approval_type='approver' WHERE id=:id"
    )->execute([':id' => $post1['id']]);
    $beforePastUpdate = social_get_post($pdo, $post1['id']);
    assert_true($beforePastUpdate !== null, 'Post exists before past-time update test');
    $origAuditCountBeforePast = count($beforePastUpdate['audit_logs']);
    $updatePastBlocked = false;
    try {
        social_update_post($pdo, $config, $approver, $post1['id'], [
            'title' => $post1['title'],
            'body' => $post1['body'],
            'ig_body_override' => $post1['ig_body_override'],
            'link_url' => $post1['link_url'],
            'image_object_key' => $post1['image_object_key'],
            'image_public_url' => $post1['image_public_url'],
            'is_routine' => 1,
            'routine_category' => 'reading_group',
            'scheduled_at' => $pastUpdateTime,
            'targets' => ['main:fb', 'main:ig'],
            'expected_updated_at' => $resTimeByEd['post']['updated_at'],
        ]);
    } catch (SocialValidationException $e) {
        $updatePastBlocked = str_contains($e->getMessage(), '不可早於或等於現在');
    }
    assert_true($updatePastBlocked, 'Approver rescheduling scheduled post via social_update_post to a past time must throw SocialValidationException');
    $afterPastUpdate = social_get_post($pdo, $post1['id']);
    assert_true(
        $afterPastUpdate !== null
        && $afterPastUpdate['status'] === 'scheduled'
        && $afterPastUpdate['scheduled_at'] === $beforePastUpdate['scheduled_at']
        && $afterPastUpdate['updated_at'] === $beforePastUpdate['updated_at']
        && count($afterPastUpdate['audit_logs']) === $origAuditCountBeforePast,
        'Rejected past-time social_update_post must leave status, scheduled_at, updated_at, and audit_logs untouched'
    );

    $resTimeByApp = social_update_post($pdo, $config, $approver, $post1['id'], [
        'title' => $post1['title'],
        'body' => $post1['body'],
        'ig_body_override' => $post1['ig_body_override'],
        'link_url' => $post1['link_url'],
        'image_object_key' => $post1['image_object_key'],
        'image_public_url' => $post1['image_public_url'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => $futureAppTime,
        'targets' => ['main:fb', 'main:ig'],
        'expected_updated_at' => $resTimeByEd['post']['updated_at'],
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
        'expected_updated_at' => $resTimeByApp['post']['updated_at'],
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
            'expected_updated_at' => $post2['updated_at'],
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

    // 10. Transaction ROLLBACK on exception: update on missing post must not leave open transaction on same PDO
    $notFoundCaught = false;
    try {
        social_update_post($pdo, $config, $editor, 999999, [
            'title' => '不存在的貼文',
            'body' => '測試 rollback',
            'is_routine' => 0,
            'scheduled_at' => '2026-12-18 10:00',
            'targets' => ['events:fb'],
            'expected_updated_at' => '2026-12-18T10:00:00.000000+08:00',
        ]);
    } catch (SocialNotFoundException) {
        $notFoundCaught = true;
    }
    assert_true($notFoundCaught, 'Updating non-existent post throws SocialNotFoundException');

    // Same PDO connection must immediately succeed on a subsequent create (verifies ROLLBACK executed)
    $resAfterErr = social_create_post($pdo, $config, $editor, [
        'title' => '例外後同連線建立測試',
        'body' => '確認交易已正確回滾並釋放寫入鎖',
        'is_routine' => 0,
        'scheduled_at' => '2026-12-18 12:00',
        'targets' => ['events:fb'],
    ]);
    $post3 = $resAfterErr['post'];
    assert_true($post3['id'] > 0, 'Same PDO connection can create a post right after failed update');

    // 11. Optimistic locking: missing/blank expected_updated_at rejected at store layer (PR #2 review follow-up)
    $seenUpdatedAt = (string) $post3['updated_at'];
    foreach ([null, '', '   '] as $missingVer) {
        $missingVerBlocked = false;
        $payloadNoVer = [
            'title' => '未帶版本時間覆寫測試',
            'body' => $post3['body'],
            'is_routine' => 0,
            'scheduled_at' => '2026-12-18 12:00',
            'targets' => ['events:fb'],
        ];
        if ($missingVer !== null) {
            $payloadNoVer['expected_updated_at'] = $missingVer;
        }
        try {
            social_update_post($pdo, $config, $editor, $post3['id'], $payloadNoVer);
        } catch (SocialConflictException $e) {
            $missingVerBlocked = str_contains($e->getMessage(), 'expected_updated_at');
        }
        assert_true($missingVerBlocked, 'Direct social_update_post without non-empty expected_updated_at must throw SocialConflictException');
    }
    $unchangedPost3 = social_get_post($pdo, $post3['id']);
    assert_true(
        $unchangedPost3 !== null && $unchangedPost3['title'] === $post3['title'],
        'Post must remain unchanged when store rejects missing expected_updated_at'
    );

    // Concurrent edits on same post return 409 without overwriting
    $resEditA = social_update_post($pdo, $config, $editor, $post3['id'], [
        'title' => '編輯 A 修改後的標題',
        'body' => $post3['body'],
        'is_routine' => 0,
        'scheduled_at' => '2026-12-18 12:00',
        'targets' => ['events:fb'],
        'expected_updated_at' => $seenUpdatedAt,
    ]);
    assert_true($resEditA['post']['title'] === '編輯 A 修改後的標題', 'Editor A save with matching updated_at succeeds');
    assert_true($resEditA['post']['updated_at'] !== $seenUpdatedAt, 'updated_at advances strictly after update');

    $staleBlocked = false;
    try {
        social_update_post($pdo, $config, $approver, $post3['id'], [
            'title' => $post3['title'],
            'body' => '編輯 B 拿舊版本試圖覆蓋',
            'is_routine' => 0,
            'scheduled_at' => '2026-12-18 12:00',
            'targets' => ['events:fb'],
            'expected_updated_at' => $seenUpdatedAt,
        ]);
    } catch (SocialConflictException $e) {
        $staleBlocked = str_contains($e->getMessage(), '剛被別人改過');
    }
    assert_true($staleBlocked, 'Stale expected_updated_at must throw SocialConflictException (409)');

    $reloadedPost3 = social_get_post($pdo, $post3['id']);
    assert_true(
        $reloadedPost3 !== null && $reloadedPost3['title'] === '編輯 A 修改後的標題',
        'Editor A title must remain intact after Editor B stale conflict'
    );

    // Verify transaction rolled back cleanly after optimistic lock conflict too
    $resAfterConflict = social_create_post($pdo, $config, $editor, [
        'title' => '樂觀鎖衝突後同連線仍可寫入',
        'body' => '交易乾淨回滾驗證',
        'is_routine' => 0,
        'scheduled_at' => '2026-12-19 09:00',
        'targets' => ['events:fb'],
    ]);
    assert_true($resAfterConflict['post']['id'] > 0, 'Same PDO connection remains usable after optimistic-lock rollback');

    // 12. Five-platform validation (Threads 500 chars / <=5 distinct URLs, Telegram 1024 photo caption, Discord 2000 chars)
    $multiConfig = $config;
    $multiConfig['channels_by_key']['main']['threads_enabled'] = true;
    $multiConfig['channels_by_key']['main']['telegram_enabled'] = true;
    $multiConfig['channels_by_key']['main']['discord_enabled'] = true;

    $resMulti = social_create_post($pdo, $multiConfig, $editor, [
        'title' => '五家平台同步貼文測試',
        'body' => '五家同步內文（簡潔版）。',
        'image_object_key' => 'social/20261208-333333333333.jpg',
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-20 09:00',
        'targets' => ['main:fb', 'main:ig', 'main:threads', 'main:telegram', 'main:discord'],
    ]);
    assert_true(count($resMulti['post']['targets']) === 5, 'Post supports all 5 API platforms when enabled');

    // Threads > 5 distinct URLs blocked
    $thUrlBlocked = false;
    try {
        social_create_post($pdo, $multiConfig, $editor, [
            'title' => 'Threads 連結超限測試',
            'body' => "https://a.example.org/1\nhttps://a.example.org/2\nhttps://a.example.org/3\nhttps://a.example.org/4\nhttps://a.example.org/5\nhttps://a.example.org/6",
            'is_routine' => 1,
            'routine_category' => 'reading_group',
            'scheduled_at' => '2026-12-20 10:00',
            'targets' => ['main:threads'],
        ]);
    } catch (SocialValidationException $e) {
        $thUrlBlocked = str_contains($e->getMessage(), '不重複連結不可超過 5 個');
    }
    assert_true($thUrlBlocked, 'Threads with >5 distinct URLs must be rejected');

    // Telegram photo caption > 1024 chars blocked
    $tgCapBlocked = false;
    try {
        social_create_post($pdo, $multiConfig, $editor, [
            'title' => 'TG 附圖圖說超限測試',
            'body' => str_repeat('測', 1025),
            'image_object_key' => 'social/20261208-333333333333.jpg',
            'is_routine' => 1,
            'routine_category' => 'reading_group',
            'scheduled_at' => '2026-12-20 11:00',
            'targets' => ['main:telegram'],
        ]);
    } catch (SocialValidationException $e) {
        $tgCapBlocked = str_contains($e->getMessage(), '1,024 字');
    }
    assert_true($tgCapBlocked, 'Telegram image post caption > 1024 chars must be rejected');

    // Discord > 2000 chars blocked
    $dcLenBlocked = false;
    try {
        social_create_post($pdo, $multiConfig, $editor, [
            'title' => 'Discord 超限測試',
            'body' => str_repeat('字', 2001),
            'is_routine' => 1,
            'routine_category' => 'reading_group',
            'scheduled_at' => '2026-12-20 12:00',
            'targets' => ['main:discord'],
        ]);
    } catch (SocialValidationException $e) {
        $dcLenBlocked = str_contains($e->getMessage(), '2,000 字');
    }
    assert_true($dcLenBlocked, 'Discord post > 2000 chars must be rejected');

    // Legacy v0.5.1 DB auto-migration via social_open_db()
    $migState = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_mig_' . bin2hex(random_bytes(4));
    mkdir($migState, 0750, true);
    try {
        $migDbPath = $migState . DIRECTORY_SEPARATOR . 'social.sqlite';
        $rawPdo = new PDO('sqlite:' . $migDbPath);
        $rawPdo->exec(
            "CREATE TABLE social_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL,
                ig_body_override TEXT NOT NULL DEFAULT '', link_url TEXT NOT NULL DEFAULT '',
                image_object_key TEXT NOT NULL DEFAULT '', image_public_url TEXT NOT NULL DEFAULT '',
                is_routine INTEGER NOT NULL DEFAULT 0, routine_category TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, scheduled_at TEXT NOT NULL, created_by TEXT NOT NULL,
                updated_by TEXT NOT NULL, submitted_at TEXT NOT NULL DEFAULT '',
                approved_by TEXT NOT NULL DEFAULT '', approved_at TEXT NOT NULL DEFAULT '',
                approval_type TEXT NOT NULL DEFAULT '', rejected_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE social_post_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
                channel_key TEXT NOT NULL,
                platform TEXT NOT NULL CHECK (platform IN ('fb', 'ig')),
                target_status TEXT NOT NULL CHECK (target_status IN ('pending', 'dispatching', 'published', 'failed', 'cancelled')),
                idempotency_key TEXT NOT NULL UNIQUE,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                remote_container_id TEXT NOT NULL DEFAULT '',
                remote_post_id TEXT NOT NULL DEFAULT '',
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '',
                last_attempt_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO social_posts (title, body, status, scheduled_at, created_by, updated_by, created_at, updated_at)
            VALUES ('舊版貼文', '舊版內文', 'published', '2026-12-31T10:00:00+08:00', 'ed@example.org', 'ed@example.org', '2026-12-30T10:00:00+08:00', '2026-12-30T10:00:00+08:00');
            INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key, remote_post_id)
            VALUES (1, 'main', 'fb', 'published', 'post_1_main_fb', 'fb_legacy_99');"
        );
        $rawPdo = null;

        $migCfg = $multiConfig;
        $migCfg['state_dir'] = $migState;
        $migCfg['db_path'] = $migDbPath;
        $migPdo = social_open_db($migCfg);
        $migratedRow = $migPdo->query("SELECT remote_post_id, remote_post_url FROM social_post_targets WHERE id = 1")->fetch();
        assert_true($migratedRow['remote_post_id'] === 'fb_legacy_99' && $migratedRow['remote_post_url'] === '', 'PHP migration preserves existing target rows and adds remote_post_url');
        $migPdo->exec("INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key, remote_post_url) VALUES (1, 'main', 'discord', 'published', 'post_1_main_discord', 'https://discord.com/channels/1/2/3')");
        $migPdo = null;
    } finally {
        remove_tree($migState);
    }

    echo "OK: SQLite store, rollback, optimistic locking, server URL derivation, guardrails, 5-platform validation, migration, and audit immutability verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_STATE_DIR');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpState);
}
