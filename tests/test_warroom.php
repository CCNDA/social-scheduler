<?php
declare(strict_types=1);

/**
 * Automated tests for Social Warroom 11-channel overview (`lib/warroom.php`, `public/index.php`, `public/api.php`).
 *
 * Covers:
 * - Missing snapshot fail-safe (no HTTP 500, live SQLite stats still populated, unknown metrics stay null)
 * - Corrupt JSON, invalid schema_version, missing/timezone-less generated_at, malformed channels
 * - Staleness detection (>24h expired, >+300s future) + exact boundary negative controls (86400s, +300s)
 * - Strict URL whitelist (blocks javascript:, data:, vbscript:, ftp:, protocol-relative, newline injection)
 * - XSS HTML escaping across all snapshot text fields & secret/unexpected key allowlist stripping
 * - Strict null vs 0 & nullable boolean preservation (never fakes 0 or false)
 * - Live SQLite + snapshot merge across 11 canonical channels + extra channels
 * - Read-only GET api.php?action=warroom RBAC enforcement (service_token 403, unauthorized 403, viewer/editor/approver 200, POST blocked)
 */

require_once dirname(__DIR__) . '/public/index.php';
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

/**
 * @param list<array<string, mixed>> $channels
 * @return array<string, array<string, mixed>>
 */
function index_by_id(array $channels): array
{
    $out = [];
    foreach ($channels as $ch) {
        $out[(string) $ch['id']] = $ch;
    }
    return $out;
}

$tmpRoot = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_warroom_' . bin2hex(random_bytes(5));
$stateDir = $tmpRoot . DIRECTORY_SEPARATOR . 'state';
$dataDir = $tmpRoot . DIRECTORY_SEPARATOR . 'data';
mkdir($stateDir, 0750, true);
mkdir($dataDir, 0750, true);

$snapshotPath = $dataDir . DIRECTORY_SEPARATOR . 'warroom_snapshot.json';
$tz = new DateTimeZone('Asia/Taipei');
$fixedNow = new DateTimeImmutable('2026-12-26T20:00:00+08:00', $tz);

try {
    putenv('SOCIAL_CONFIG_DIR');
    putenv("SOCIAL_STATE_DIR={$stateDir}");
    putenv("SOCIAL_WARROOM_SNAPSHOT_PATH={$snapshotPath}");
    putenv('APP_BASE_URL=https://social.example.org');
    putenv('AUTH_ALLOWED_EMAIL_DOMAIN=example.org');
    putenv('MEDIA_STORAGE_DRIVER=local');

    $config = social_load_config();
    $pdo = social_open_db($config);

    $editor = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org']);
    $approver = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org']);

    // Seed live SQLite data:
    // 1) 1 scheduled post targeting main:fb + main:ig
    // 2) 1 pending_approval post targeting prayer:fb
    // 3) 1 draft post targeting main:fb
    $im = imagecreatetruecolor(60, 60);
    ob_start();
    imagepng($im);
    $pngBytes = (string) ob_get_clean();
    unset($im);
    $img = social_store_uploaded_image($config, $pngBytes);

    $futureDay1 = (new DateTimeImmutable('+1 day', $tz))->format('Y-m-d') . ' 19:00';
    $futureDay2 = (new DateTimeImmutable('+2 days', $tz))->format('Y-m-d') . ' 09:00';
    $futureDay3 = (new DateTimeImmutable('+3 days', $tz))->format('Y-m-d') . ' 12:00';

    $pSched = social_create_post($pdo, $config, $editor, [
        'title' => '已核可排程測試',
        'body' => '協會 FB 與 IG 排程測試內文。',
        'image_object_key' => $img['object_key'],
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => $futureDay1,
        'targets' => ['main:fb', 'main:ig'],
    ])['post'];
    social_approve_post($pdo, $config, $editor, $pSched['id'], (string) $pSched['updated_at']);

    $pPend = social_create_post($pdo, $config, $editor, [
        'title' => '為孩子禱告待核可貼文',
        'body' => '非例行特別代禱公告。',
        'is_routine' => 0,
        'scheduled_at' => $futureDay2,
        'targets' => ['prayer:fb'],
    ])['post'];
    social_submit_post($pdo, $config, $editor, $pPend['id']);

    social_create_post($pdo, $config, $editor, [
        'title' => '草稿貼文不計入排程',
        'body' => '草稿內容。',
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => $futureDay3,
        'targets' => ['main:fb'],
    ]);

    // -------------------------------------------------------------------------
    // 1. Missing snapshot: fail-safe (no 500), 11 channels aligned, live SQLite preserved, unknowns stay null
    // -------------------------------------------------------------------------
    $missing = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($missing['snapshot_state'] === 'missing', 'Missing snapshot file yields snapshot_state=missing');
    assert_true(count($missing['channels']) === 11, 'Missing snapshot still returns all 11 canonical channels');
    assert_true($missing['summary']['association_total'] === 9, 'Canonical catalog has 9 association channels');
    assert_true($missing['summary']['pray4kids_total'] === 2, 'Canonical catalog has 2 pray4kids channels');
    assert_true($missing['summary']['association_all_posted_today'] === null, 'Missing snapshot keeps association_all_posted_today=null (not false/true)');
    assert_true($missing['summary']['platform_scheduled_posts'] === 1, 'Live SQLite scheduled_posts=1 even when snapshot missing');
    assert_true($missing['summary']['platform_pending_approval_posts'] === 1, 'Live SQLite pending_approval_posts=1 even when snapshot missing');
    assert_true($missing['summary']['platform_draft_posts'] === 1, 'Live SQLite draft_posts=1');
    assert_true($missing['summary']['unread_dm_total'] === null, 'Unread DM total is null (never fake 0) when missing');
    assert_true($missing['summary']['unread_comment_total'] === null, 'Unread comment total is null (never fake 0) when missing');

    $mById = index_by_id($missing['channels']);
    assert_true($mById['ccnda_fb']['scheduled_count'] === 1, 'ccnda_fb receives live SQLite scheduled_count=1');
    assert_true($mById['ccnda_ig']['scheduled_count'] === 1, 'ccnda_ig receives live SQLite scheduled_count=1');
    assert_true($mById['pray4kids_fb']['pending_approval_count'] === 1, 'pray4kids_fb receives live SQLite pending_approval_count=1');
    assert_true($mById['ccnda_tg']['scheduled_count'] === null, 'Non-platform channel ccnda_tg keeps scheduled_count=null (never fake 0)');
    assert_true($mById['ccnda_tg']['followers'] === null, 'Missing snapshot keeps followers=null');
    assert_true($mById['ccnda_tg']['engagement_7d'] === null, 'Missing snapshot keeps engagement_7d=null');
    assert_true($mById['ccnda_tg']['unread_dm_count'] === null, 'Missing snapshot keeps unread_dm_count=null');
    assert_true($mById['ccnda_tg']['missing_today'] === null, 'Missing snapshot keeps missing_today=null');

    $htmlMissing = social_render_main_page($config, $editor, social_list_posts($pdo), social_list_audit_logs($pdo), 'csrf_tok', $missing);
    assert_true(str_contains($htmlMissing, 'id="tab-warroom" aria-selected="true"'), 'Warroom tab is default homepage tab');
    assert_true(str_contains($htmlMissing, '尚未接入小秘快照（waiting／missing）'), 'Missing banner rendered cleanly');
    assert_true(str_contains($htmlMissing, '待小秘每週審核更新'), 'Missing weekly insight renders placeholder');

    // -------------------------------------------------------------------------
    // 2. Corrupt JSON -> snapshot_state=invalid (no 500)
    // -------------------------------------------------------------------------
    file_put_contents($snapshotPath, '{corrupt json!!!');
    $corrupt = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($corrupt['snapshot_state'] === 'invalid' && $corrupt['snapshot_error'] === 'invalid_json', 'Corrupt JSON yields invalid/invalid_json');
    assert_true(count($corrupt['channels']) === 11, 'Corrupt JSON still returns 11 fallback channels');
    assert_true($corrupt['summary']['platform_scheduled_posts'] === 1, 'Corrupt JSON preserves live SQLite stats');

    // -------------------------------------------------------------------------
    // 3. Invalid schema_version, missing timezone offset on generated_at, malformed channels
    // -------------------------------------------------------------------------
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v99',
        'generated_at' => '2026-12-26T19:00:00+08:00',
        'channels' => [],
    ]));
    $badVer = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($badVer['snapshot_state'] === 'invalid' && $badVer['snapshot_error'] === 'invalid_schema_version', 'Wrong schema_version rejected as invalid');

    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26 19:00:00', // missing explicit timezone offset
        'channels' => [],
    ]));
    $noTz = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($noTz['snapshot_state'] === 'invalid' && $noTz['snapshot_error'] === 'invalid_generated_at', 'generated_at without timezone offset rejected as invalid');

    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26T19:00:00+08:00',
        'channels' => [['name' => 'missing id']],
    ]));
    $badCh = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($badCh['snapshot_state'] === 'invalid' && $badCh['snapshot_error'] === 'invalid_channel_entry', 'Channel entry missing id rejected as invalid');

    // -------------------------------------------------------------------------
    // 4. Stale (>24h) & Future (>+300s) + exact boundary negative controls
    // -------------------------------------------------------------------------
    // Expired: 24h + 1s ago (2026-12-25T19:59:59+08:00)
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-25T19:59:59+08:00',
        'channels' => [],
    ]));
    $expired = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($expired['snapshot_state'] === 'stale' && $expired['stale_reason'] === 'expired', 'Snapshot 24h+1s old flagged stale/expired');

    // Boundary negative control: exactly 24h ago (86400s) -> ok
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-25T20:00:00+08:00',
        'channels' => [],
    ]));
    $exact24h = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($exact24h['snapshot_state'] === 'ok' && $exact24h['stale_reason'] === null, 'Snapshot exactly 24h (86400s) old is still ok');

    // Future: +301s ahead (2026-12-26T20:05:01+08:00) -> stale/future
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26T20:05:01+08:00',
        'channels' => [],
    ]));
    $future = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($future['snapshot_state'] === 'stale' && $future['stale_reason'] === 'future', 'Snapshot +301s in future flagged stale/future');

    $htmlFuture = social_render_warroom_body($future);
    assert_true(str_contains($htmlFuture, '快照時間異常（stale）'), 'Future stale warning rendered in HTML');

    // Boundary negative control: exactly +300s ahead -> ok
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26T20:05:00+08:00',
        'channels' => [],
    ]));
    $exactFuture = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($exactFuture['snapshot_state'] === 'ok' && $exactFuture['stale_reason'] === null, 'Snapshot exactly +300s ahead is still ok');

    // -------------------------------------------------------------------------
    // 5. URL whitelist, XSS escaping, secret stripping, null-vs-0, SQLite merge & 11-channel alignment
    // -------------------------------------------------------------------------
    $fullSnapshot = [
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26T19:30:00+08:00',
        'week_label' => '2026-W52',
        'weekly_summary' => '本週總結 <script>alert("sum")</script>',
        'access_token' => 'DUMMY_TOKEN_FIELD_NEVER_EXPOSE',
        'channels' => [
            [
                'id' => 'ccnda_fb',
                'name' => '協會 Facebook <img src=x onerror=alert(1)>',
                'platform' => 'fb',
                'owner' => '小秘 " onclick="evil()',
                'status' => 'ok',
                'status_note' => '<b>正常備註</b>',
                'last_post_at' => '2026-12-26T12:00:00+08:00',
                'last_post_url' => 'https://www.facebook.com/ccnda/posts/123',
                'last_post_title' => '<script>evilTitle()</script>',
                'missing_today' => false,
                'scheduled_count' => 2, // merges with live SQLite 1 -> 3
                'pending_approval_count' => 0,
                'followers' => 12500,
                'engagement_7d' => ['total' => 640, 'delta_pct' => 12.5, 'trend' => 'up'],
                'unread_dm_count' => 0, // explicit 0 MUST stay 0
                'unread_comment_count' => 3,
                'weekly_insight' => '建議維持 19:00 發文 <script>alert("ins")</script>',
                'api_key' => 'DUMMY_KEY_FIELD_NEVER_EXPOSE',
            ],
            [
                'id' => 'ccnda_ig',
                'platform' => 'ig',
                'owner' => '小秘',
                'status' => 'ok',
                'last_post_at' => '2026-12-26T12:05:00+08:00',
                'last_post_url' => 'javascript:alert(1)', // MUST be rejected
                'missing_today' => false,
                'scheduled_count' => null, // uses live SQLite 1
                'followers' => 0, // explicit 0 MUST stay 0
                'engagement_7d' => 0, // explicit 0 MUST stay 0
                'unread_dm_count' => null, // stays null
                'unread_comment_count' => '', // invalid string -> stays null
            ],
            [
                'id' => 'ccnda_threads',
                'platform' => 'threads',
                'status' => 'token_expiring',
                'last_post_url' => 'data:text/html,<script>alert(1)</script>', // MUST be rejected
                'missing_today' => false,
                'followers' => -10, // negative -> null
                'engagement_7d' => '42', // string -> null (no silent coercion)
                'unread_dm_count' => false, // bool -> null
            ],
            [
                'id' => 'ccnda_tg',
                'platform' => 'tg', // alias -> telegram
                'status' => 'ok',
                'last_post_url' => 'vbscript:msgbox(1)', // MUST be rejected
                'missing_today' => false,
                'scheduled_count' => null,
                'followers' => null,
            ],
            [
                'id' => 'ccnda_discord',
                'platform' => 'discord',
                'status' => 'ok',
                'last_post_url' => '//evil.example/protocol-relative', // MUST be rejected
                'missing_today' => false,
                'scheduled_count' => 4,
            ],
            [
                'id' => 'ccnda_linkedin',
                'platform' => 'linkedin',
                'status' => 'auth_failed',
                'last_post_url' => 'ftp://example.org/file', // MUST be rejected
                'missing_today' => false,
            ],
            [
                'id' => 'ccnda_whatsapp',
                'platform' => 'whatsapp',
                'status' => 'ok',
                'last_post_url' => "https://ok.example/a\nEvil", // newline -> rejected
                'missing_today' => false,
            ],
            [
                'id' => 'ccnda_x',
                'platform' => 'twitter', // alias -> x
                'status' => 'error',
                'last_post_url' => 'http://x.example.org/status/9', // http:// allowed
                'missing_today' => true, // 1 of 9 missing today!
            ],
            [
                'id' => 'ccnda_youtube',
                'platform' => 'yt', // alias -> youtube
                'status' => 'ok',
                'missing_today' => false,
                'engagement_7d' => 520,
                'engagement_7d_delta_pct' => -3.5,
            ],
            [
                'id' => 'pray4kids_fb',
                'platform' => 'fb',
                'status' => 'ok',
                'missing_today' => false,
            ],
            [
                'id' => 'pray4kids_ig',
                'platform' => 'ig',
                'status' => 'ok',
                'missing_today' => 'false', // string -> MUST stay null, not false!
            ],
        ],
    ];
    file_put_contents($snapshotPath, json_encode($fullSnapshot, JSON_UNESCAPED_UNICODE));

    $loaded = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($loaded['snapshot_state'] === 'ok', 'Valid full snapshot yields snapshot_state=ok');
    assert_true(count($loaded['channels']) === 11, 'Full snapshot has exactly 11 channels');

    $byId = index_by_id($loaded['channels']);
    // SQLite + snapshot merge checks
    assert_true($byId['ccnda_fb']['platform_scheduled_count'] === 1, 'ccnda_fb platform_scheduled_count=1');
    assert_true($byId['ccnda_fb']['snapshot_scheduled_count'] === 2, 'ccnda_fb snapshot_scheduled_count=2');
    assert_true($byId['ccnda_fb']['scheduled_count'] === 3, 'ccnda_fb merges platform(1)+snapshot(2)=3');
    assert_true($byId['ccnda_ig']['scheduled_count'] === 1, 'ccnda_ig uses live SQLite scheduled_count=1 when snapshot is null');
    assert_true($byId['pray4kids_fb']['pending_approval_count'] === 1, 'pray4kids_fb reflects live SQLite pending_approval_count=1');
    assert_true($byId['ccnda_tg']['scheduled_count'] === null, 'ccnda_tg non-platform keeps scheduled_count=null');
    assert_true($byId['ccnda_discord']['scheduled_count'] === 4, 'ccnda_discord keeps snapshot scheduled_count=4');

    // URL whitelist checks
    assert_true($byId['ccnda_fb']['last_post_url'] === 'https://www.facebook.com/ccnda/posts/123', 'Valid https URL preserved');
    assert_true($byId['ccnda_x']['last_post_url'] === 'http://x.example.org/status/9', 'Valid http URL preserved');
    assert_true($byId['ccnda_ig']['last_post_url'] === null, 'javascript: URL rejected');
    assert_true($byId['ccnda_threads']['last_post_url'] === null, 'data: URL rejected');
    assert_true($byId['ccnda_tg']['last_post_url'] === null, 'vbscript: URL rejected');
    assert_true($byId['ccnda_discord']['last_post_url'] === null, 'Protocol-relative // URL rejected');
    assert_true($byId['ccnda_linkedin']['last_post_url'] === null, 'ftp:// URL rejected');
    assert_true($byId['ccnda_whatsapp']['last_post_url'] === null, 'URL with newline control char rejected');

    // Strict null vs 0 & bool checks
    assert_true($byId['ccnda_fb']['unread_dm_count'] === 0, 'Explicit 0 unread_dm_count preserved as 0');
    assert_true($byId['ccnda_ig']['followers'] === 0, 'Explicit 0 followers preserved as 0');
    assert_true($byId['ccnda_ig']['engagement_7d'] === 0, 'Explicit 0 engagement_7d preserved as 0');
    assert_true($byId['ccnda_ig']['unread_dm_count'] === null, 'null unread_dm_count stays null');
    assert_true($byId['ccnda_ig']['unread_comment_count'] === null, 'Empty string unread_comment_count becomes null');
    assert_true($byId['ccnda_threads']['followers'] === null, 'Negative followers becomes null');
    assert_true($byId['ccnda_threads']['engagement_7d'] === null, 'String engagement_7d becomes null');
    assert_true($byId['ccnda_threads']['unread_dm_count'] === null, 'Boolean unread_dm_count becomes null');
    assert_true($byId['pray4kids_ig']['missing_today'] === null, 'String "false" missing_today becomes null');
    assert_true($byId['ccnda_youtube']['engagement_7d'] === 520 && $byId['ccnda_youtube']['engagement_7d_trend'] === 'down', 'Scalar engagement_7d + negative delta derives down trend');

    // Summary KPI checks
    assert_true($loaded['summary']['association_posted_today'] === 8, '8 of 9 association channels posted today');
    assert_true($loaded['summary']['association_missing_today'] === 1, '1 association channel missing today');
    assert_true($loaded['summary']['association_all_posted_today'] === false, 'association_all_posted_today=false when 1 missing');
    assert_true($loaded['summary']['attention_channels_count'] === 3, 'attention_channels_count=3 (token_expiring + auth_failed + error)');
    assert_true($loaded['summary']['unread_dm_total'] === 0 && $loaded['summary']['unread_dm_known_channels'] === 1, 'Explicit 0 DM reported accurately with known_channels=1');
    assert_true($loaded['summary']['unread_comment_total'] === 3 && $loaded['summary']['unread_comment_known_channels'] === 1, 'Unread comment total aggregates known channels');

    // Secret stripping check
    $jsonOut = json_encode($loaded, JSON_UNESCAPED_UNICODE);
    assert_true(is_string($jsonOut) && !str_contains($jsonOut, 'DUMMY_TOKEN_FIELD_NEVER_EXPOSE'), 'Top-level unexpected secret stripped from payload');
    assert_true(!str_contains($jsonOut, 'DUMMY_KEY_FIELD_NEVER_EXPOSE'), 'Channel-level unexpected api_key stripped from payload');

    // XSS escaping check in rendered HTML
    $htmlFull = social_render_main_page($config, $editor, social_list_posts($pdo), social_list_audit_logs($pdo), 'csrf_tok', $loaded);
    assert_true(!str_contains($htmlFull, '<script>alert("sum")</script>'), 'weekly_summary XSS escaped');
    assert_true(!str_contains($htmlFull, '<img src=x onerror=alert(1)>'), 'channel name XSS escaped');
    assert_true(!str_contains($htmlFull, '<script>evilTitle()</script>'), 'last_post_title XSS escaped');
    assert_true(!str_contains($htmlFull, '<script>alert("ins")</script>'), 'weekly_insight XSS escaped');
    assert_true(!str_contains($htmlFull, 'javascript:alert(1)'), 'javascript: URL never rendered in HTML');
    assert_true(!str_contains($htmlFull, 'vbscript:msgbox(1)'), 'vbscript: URL never rendered in HTML');
    assert_true(!str_contains($htmlFull, 'DUMMY_TOKEN_FIELD_NEVER_EXPOSE'), 'Secret never rendered in HTML');
    assert_true(str_contains($htmlFull, 'href="https://www.facebook.com/ccnda/posts/123" target="_blank" rel="noopener noreferrer"'), 'Safe https URL rendered with noopener noreferrer');

    // -------------------------------------------------------------------------
    // 6. All 9 association channels posted today -> association_all_posted_today === true
    // -------------------------------------------------------------------------
    $fullSnapshot['channels'][7]['missing_today'] = false; // ccnda_x now posted
    file_put_contents($snapshotPath, json_encode($fullSnapshot, JSON_UNESCAPED_UNICODE));
    $allPosted = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($allPosted['summary']['association_all_posted_today'] === true, 'association_all_posted_today=true when all 9 association channels have missing_today=false');
    assert_true($allPosted['summary']['association_posted_today'] === 9, 'association_posted_today=9');
    assert_true($allPosted['summary']['today_snapshot_valid'] === true, 'Same-day ok snapshot has today_snapshot_valid=true');

    // -------------------------------------------------------------------------
    // 6b. M1 regression guards: stale snapshot & cross-day snapshot (yesterday 23:00 -> today 09:00 UTC+8)
    //     MUST NOT report missing_today=false as "今日已發" or "9/9 已發齊"
    // -------------------------------------------------------------------------
    // Case A: Stale snapshot (3 days old, all 9 had missing_today=false)
    $staleAllPostedSnap = $fullSnapshot;
    $staleAllPostedSnap['generated_at'] = '2026-12-23T19:30:00+08:00';
    file_put_contents($snapshotPath, json_encode($staleAllPostedSnap, JSON_UNESCAPED_UNICODE));
    $staleLoaded = social_warroom_load($config, $pdo, $fixedNow);
    assert_true($staleLoaded['snapshot_state'] === 'stale', '3-day-old snapshot yields snapshot_state=stale');
    assert_true($staleLoaded['summary']['today_snapshot_valid'] === false, 'Stale snapshot has today_snapshot_valid=false');
    assert_true($staleLoaded['summary']['association_all_posted_today'] === null, 'Stale snapshot MUST NOT show association_all_posted_today=true');
    assert_true($staleLoaded['summary']['association_posted_today'] === 0, 'Stale snapshot sets association_posted_today=0');
    assert_true($staleLoaded['summary']['association_unknown_today'] === 9, 'Stale snapshot marks all 9 association channels unknown today');
    foreach ($staleLoaded['channels'] as $ch) {
        assert_true($ch['missing_today'] === null, "Stale snapshot clears missing_today to null for {$ch['id']}");
    }
    $htmlStaleM1 = social_render_warroom_body($staleLoaded);
    assert_true(!str_contains($htmlStaleM1, '已發齊'), 'Stale snapshot HTML MUST NOT render 已發齊');
    assert_true(!str_contains($htmlStaleM1, '今日已發'), 'Stale snapshot HTML MUST NOT render 今日已發');
    assert_true(str_contains($htmlStaleM1, '快照已過期，今日發文狀態未知'), 'Stale snapshot HTML renders stale unknown subtext');

    // Case B: Cross-day snapshot (generated yesterday 23:00+08:00, read today 09:00+08:00 -> <24h ok, but different Taiwan calendar day)
    $crossDaySnap = $fullSnapshot;
    $crossDaySnap['generated_at'] = '2026-12-25T23:00:00+08:00';
    file_put_contents($snapshotPath, json_encode($crossDaySnap, JSON_UNESCAPED_UNICODE));
    $nextMorning = new DateTimeImmutable('2026-12-26T09:00:00+08:00', $tz);
    $crossLoaded = social_warroom_load($config, $pdo, $nextMorning);
    assert_true($crossLoaded['snapshot_state'] === 'ok', 'Yesterday 23:00 -> today 09:00 (10h age) keeps snapshot_state=ok');
    assert_true($crossLoaded['summary']['today_snapshot_valid'] === false, 'Cross-day snapshot has today_snapshot_valid=false');
    assert_true($crossLoaded['summary']['association_all_posted_today'] === null, 'Cross-day snapshot MUST NOT claim today all posted');
    assert_true($crossLoaded['summary']['association_posted_today'] === 0, 'Cross-day snapshot resets association_posted_today=0');
    assert_true($crossLoaded['summary']['association_unknown_today'] === 9, 'Cross-day snapshot marks all 9 association channels unknown today');
    foreach ($crossLoaded['channels'] as $ch) {
        assert_true($ch['missing_today'] === null, "Cross-day snapshot clears missing_today to null for {$ch['id']}");
    }
    $htmlCrossM1 = social_render_warroom_body($crossLoaded);
    assert_true(!str_contains($htmlCrossM1, '已發齊'), 'Cross-day snapshot HTML MUST NOT render 已發齊');
    assert_true(!str_contains($htmlCrossM1, '今日已發'), 'Cross-day snapshot HTML MUST NOT render 今日已發');
    assert_true(str_contains($htmlCrossM1, '快照為跨日前一日資料，待今日巡檢更新'), 'Cross-day snapshot HTML renders cross-day subtext');

    // Also verify UTC timestamp equivalent to Taiwan yesterday 23:00 (15:00Z) read at Taiwan today 09:00 (01:00Z)
    $crossDayUtcSnap = $fullSnapshot;
    $crossDayUtcSnap['generated_at'] = '2026-12-25T15:00:00Z';
    file_put_contents($snapshotPath, json_encode($crossDayUtcSnap, JSON_UNESCAPED_UNICODE));
    $crossUtcLoaded = social_warroom_load($config, $pdo, new DateTimeImmutable('2026-12-26T01:00:00Z'));
    assert_true($crossUtcLoaded['snapshot_state'] === 'ok' && $crossUtcLoaded['summary']['today_snapshot_valid'] === false, 'UTC cross-day (Taiwan 23:00 -> 09:00) yields today_snapshot_valid=false');
    assert_true($crossUtcLoaded['summary']['association_all_posted_today'] === null, 'UTC cross-day keeps association_all_posted_today=null');

    // -------------------------------------------------------------------------
    // 7. Partial snapshot (3 channels + 1 extra channel) -> aligns all 11 canonical + appends extra
    // -------------------------------------------------------------------------
    file_put_contents($snapshotPath, json_encode([
        'schema_version' => 'social_warroom/v1',
        'generated_at' => '2026-12-26T19:30:00+08:00',
        'channels' => [
            ['id' => 'ccnda_fb', 'status' => 'ok', 'missing_today' => false],
            ['id' => 'pray4kids_fb', 'status' => 'ok', 'missing_today' => false],
            ['id' => 'partner_fb', 'name' => '合作友會 FB', 'platform' => 'fb', 'status' => 'ok', 'missing_today' => false],
        ],
    ], JSON_UNESCAPED_UNICODE));
    $partial = social_warroom_load($config, $pdo, $fixedNow);
    assert_true(count($partial['channels']) === 12, 'Partial snapshot keeps all 11 canonical channels + 1 extra = 12');
    assert_true($partial['channels'][0]['id'] === 'ccnda_fb' && $partial['channels'][10]['id'] === 'pray4kids_ig', 'Canonical 11 order preserved');
    assert_true($partial['channels'][11]['id'] === 'partner_fb' && $partial['channels'][11]['group'] === 'other', 'Extra channel appended under group=other');
    $pById = index_by_id($partial['channels']);
    assert_true($pById['ccnda_youtube']['in_snapshot'] === false && $pById['ccnda_youtube']['status'] === 'unknown', 'Omitted canonical channel marked in_snapshot=false, status=unknown');
    assert_true($partial['summary']['association_all_posted_today'] === null, 'Partial association coverage keeps association_all_posted_today=null');

    // -------------------------------------------------------------------------
    // 8. HTTP API RBAC & Read-Only Enforcement (GET action=warroom & bootstrap)
    // -------------------------------------------------------------------------
    $resSvc = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_HOST' => 'social.example.org',
    ], ['action' => 'warroom'], [], []);
    assert_true($resSvc['status'] === 403, 'Service token denied 403 on GET warroom');

    $resWrongDom = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'guest@evil.org',
    ], ['action' => 'warroom'], [], []);
    assert_true($resWrongDom['status'] === 403, 'Unauthorized email domain denied 403 on GET warroom');

    foreach (['viewer@example.org', 'editor@example.org', 'approver@example.org'] as $email) {
        $resOk = social_handle_api_request($config, $pdo, [
            'REQUEST_METHOD' => 'GET',
            'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => $email,
        ], ['action' => 'warroom'], [], []);
        assert_true(
            $resOk['status'] === 200 && !empty($resOk['body']['ok']) && isset($resOk['body']['warroom']['channels']),
            "Authenticated {$email} allowed GET warroom (200)"
        );
    }

    $resBoot = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'viewer@example.org',
    ], ['action' => 'bootstrap'], [], []);
    assert_true(
        $resBoot['status'] === 200 && isset($resBoot['body']['warroom']['snapshot_state']),
        'GET bootstrap includes warroom payload'
    );

    // Negative control: POST action=warroom MUST NOT be accepted even with approver + CSRF + Same-Origin
    $csrf = social_csrf_token();
    $resPostWarroom = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'warroom'], [], [], '{}');
    assert_true($resPostWarroom['status'] === 400, 'POST action=warroom is rejected (read-only endpoint)');

    echo "OK: Social Warroom snapshot validation, staleness, URL/XSS sanitization, null-vs-0, SQLite merge, 11-channel alignment, and API RBAC verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_CONFIG_DIR');
    putenv('SOCIAL_STATE_DIR');
    putenv('SOCIAL_WARROOM_SNAPSHOT_PATH');
    putenv('APP_BASE_URL');
    putenv('AUTH_ALLOWED_EMAIL_DOMAIN');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
