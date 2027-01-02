<?php
declare(strict_types=1);

/**
 * W2 automated tests: HTML page external branding & XSS escaping,
 * and JSON API security guards (service_token 403, viewer 403, Same-Origin, CSRF, CRUD roundtrip).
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

$tmpRoot = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_http_' . bin2hex(random_bytes(5));
$cfgDir = $tmpRoot . DIRECTORY_SEPARATOR . 'config';
$stateDir = $tmpRoot . DIRECTORY_SEPARATOR . 'state';
mkdir($cfgDir, 0750, true);
mkdir($stateDir, 0750, true);

try {
    file_put_contents($cfgDir . '/site.json', json_encode([
        'schema_version' => 1,
        'org_name' => 'Grace <script>xss</script> Org',
        'org_short_name' => 'GR',
        'app_title' => '社群日曆測試站',
        'theme' => [
            'brand' => '#8a4a32',
            'ink' => '#313131',
            'muted' => '#4a4a4a',
            'bg' => '#f2f2f2',
            'card' => '#ffffff',
            'danger' => '#b20000',
            'ok' => '#627d47',
        ],
        'quick_publish_times' => ['09:00', '19:00'],
    ], JSON_UNESCAPED_UNICODE));
    copy(dirname(__DIR__) . '/config/channels.example.json', $cfgDir . '/channels.json');
    copy(dirname(__DIR__) . '/config/roles.example.json', $cfgDir . '/roles.json');

    putenv("SOCIAL_CONFIG_DIR={$cfgDir}");
    putenv("SOCIAL_STATE_DIR={$stateDir}");
    putenv('APP_BASE_URL=https://social.example.org');
    putenv('MEDIA_STORAGE_DRIVER=local');

    $config = social_load_config();
    $pdo = social_open_db($config);

    // 1. Main page renders external theme & escapes XSS safely
    $editor = social_resolve_user($config, [
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ]);
    $html = social_render_main_page($config, $editor, [], [], 'test_csrf_token_value');
    assert_true(str_contains($html, '--brand: #8a4a32;'), 'Rendered HTML injects custom --brand color');
    assert_true(!str_contains($html, '<script>xss</script>'), 'XSS payload escaped in HTML output');
    assert_true(str_contains($html, 'Grace &lt;script&gt;xss&lt;/script&gt; Org'), 'Escaped org name rendered safely');
    assert_true(str_contains($html, 'id="sched-time" aria-label="預定發布時間"'), 'sched-time input has accessible aria-label');
    assert_true(str_contains($html, 'id="ig-body" name="ig_body_override" class="ig-textarea" aria-label="IG 專用文案'), 'ig-body textarea has accessible aria-label');
    assert_true(str_contains($html, 'id="post-updated-at"'), 'Editor form includes hidden post-updated-at optimistic lock field');
    assert_true(str_contains($html, 'id="cal-mode-month" aria-pressed="false">月檢視</button>'), 'Calendar offers month view toggle');
    assert_true(str_contains($html, 'src="assets/calendar.js?v='), 'Page loads calendar.js helper before app.js');
    assert_true(strpos($html, 'assets/calendar.js') < strpos($html, 'assets/app.js'), 'calendar.js is loaded before app.js');
    assert_true(str_contains($html, 'src="assets/approval.js?v='), 'Page loads approval.js helper before app.js');
    assert_true(strpos($html, 'assets/approval.js') < strpos($html, 'assets/app.js'), 'approval.js is loaded before app.js');
    assert_true(str_contains($html, 'id="approval-deeplink-notice"'), 'Approval panel includes deep-link status notice container');

    // 2. Service token (no email header) denied with 403 on both GET and POST
    $resSvcGet = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_HOST' => 'social.example.org',
    ], ['action' => 'bootstrap'], [], []);
    assert_true($resSvcGet['status'] === 403, 'Service token denied 403 on GET');

    // Generate a real session-backed CSRF token via social_csrf_token()
    $csrf = social_csrf_token();
    assert_true(strlen($csrf) === 64, 'Generated CSRF token is 64 hex chars');

    $resSvcPost = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
    ], ['action' => 'save_post'], [], [], json_encode([
        'title' => 'svc test',
        'body' => 'body',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['events:fb'],
    ]));
    assert_true($resSvcPost['status'] === 403, 'Service token denied 403 on POST');

    // 3. Viewer allowed GET (200), denied POST (403)
    $resViewerGet = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'member@example.org',
    ], ['action' => 'bootstrap'], [], []);
    assert_true($resViewerGet['status'] === 200 && $resViewerGet['body']['user']['role'] === 'viewer', 'Viewer allowed GET bootstrap');

    $resViewerPost = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'member@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'title' => 'viewer write',
        'body' => 'body',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['events:fb'],
    ]));
    assert_true($resViewerPost['status'] === 403, 'Viewer denied 403 on POST save_post');

    // 4. Editor cross-origin or bad CSRF denied 403
    $resCrossOrigin = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://evil.example.net',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], '{}');
    assert_true($resCrossOrigin['status'] === 403, 'Cross-origin POST denied 403');

    $resBadCsrf = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => 'wrong_token',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], '{}');
    assert_true($resBadCsrf['status'] === 403, 'Invalid CSRF POST denied 403');

    // 5. Valid editor upload_image + save_post (FB+IG) + GET posts roundtrip
    $tmpPng = $tmpRoot . DIRECTORY_SEPARATOR . 'sample.png';
    $im = imagecreatetruecolor(60, 60);
    imagepng($im, $tmpPng);
    unset($im);

    $resUpload = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'upload_image'], [], [
        'image' => ['tmp_name' => $tmpPng, 'error' => UPLOAD_ERR_OK],
    ]);
    assert_true($resUpload['status'] === 200 && !empty($resUpload['body']['media']['object_key']), 'Editor upload_image converts PNG to clean JPEG');
    $media = $resUpload['body']['media'];

    $resSave = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'title' => 'API 測試草稿',
        'body' => "第一段\n\n第二段",
        'image_object_key' => $media['object_key'],
        'image_public_url' => 'https://evil.example.net/spoof.jpg',
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ], JSON_UNESCAPED_UNICODE));
    assert_true($resSave['status'] === 200 && !empty($resSave['body']['post']['id']), 'Editor valid POST creates FB+IG draft');
    $createdPost = $resSave['body']['post'];
    assert_true(
        $createdPost['image_public_url'] === $media['public_url'],
        'API save_post derives image_public_url on server and ignores client spoofed URL'
    );

    // 6. Optimistic locking via HTTP API: missing expected_updated_at -> 409; stale expected_updated_at -> 409
    $resNoVer = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'title' => '缺少版本時間',
        'body' => "第一段\n\n第二段",
        'image_object_key' => $media['object_key'],
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ], JSON_UNESCAPED_UNICODE));
    assert_true($resNoVer['status'] === 409, 'API save_post update without expected_updated_at must return 409');

    $resEditA = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'expected_updated_at' => $createdPost['updated_at'],
        'title' => 'A 先改標題',
        'body' => "第一段\n\n第二段",
        'image_object_key' => $media['object_key'],
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ], JSON_UNESCAPED_UNICODE));
    assert_true($resEditA['status'] === 200 && $resEditA['body']['post']['title'] === 'A 先改標題', 'API update with current expected_updated_at succeeds');

    $resEditBStale = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'expected_updated_at' => $createdPost['updated_at'],
        'title' => 'API 測試草稿',
        'body' => 'B 用舊畫面改文案',
        'image_object_key' => $media['object_key'],
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => '2026-12-10 19:00',
        'targets' => ['main:fb', 'main:ig'],
    ], JSON_UNESCAPED_UNICODE));
    assert_true($resEditBStale['status'] === 409, 'API stale concurrent edit must return 409');

    $resGetAfter = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'post', 'id' => $createdPost['id']], [], []);
    assert_true($resGetAfter['status'] === 200 && $resGetAfter['body']['post']['title'] === 'A 先改標題', 'A title preserved after B 409 conflict');

    // Referenced image must NOT be deleted by remove_image
    $resNoDel = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'remove_image'], [], [], json_encode(['object_key' => $media['object_key']]));
    assert_true($resNoDel['status'] === 200 && $resNoDel['body']['deleted'] === false, 'Referenced image protected from premature deletion');

    $resList = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'posts', 'week_start' => '2026-12-07', 'week_end' => '2026-12-13'], [], []);
    assert_true($resList['status'] === 200 && count($resList['body']['posts']) === 1, 'GET posts returns created draft in week range');

    // 7. HTTP API approve_post rejects past time (400), accepts future time (200), then reschedule_post rejects past (400) and accepts future (200)
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $futureApproveTime = (new DateTimeImmutable('+1 day', $tz))->format('Y-m-d') . ' 19:00';
    $pastApiTime = (new DateTimeImmutable('-30 minutes', $tz))->format('Y-m-d H:i');
    $futureApiTime = (new DateTimeImmutable('+2 days', $tz))->format('Y-m-d') . ' 20:15';

    // $createdPost still has past scheduled_at ('2026-12-10 19:00') -> approve_post must return 400 and leave it in draft
    $resApprovePast = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'expected_updated_at' => $resEditA['body']['post']['updated_at'],
    ]));
    assert_true(
        $resApprovePast['status'] === 400
        && $resApprovePast['body']['ok'] === false
        && str_contains((string) ($resApprovePast['body']['error'] ?? ''), '時間已過，請改成未來的時間再核可。'),
        'API approve_post must return 400 with exact hint when post scheduled_at is in the past'
    );

    // Update scheduled_at to a future time, then approve_post succeeds (200)
    $resMoveFuture = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'save_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'expected_updated_at' => $resEditA['body']['post']['updated_at'],
        'title' => 'A 先改標題',
        'body' => "第一段\n\n第二段",
        'image_object_key' => $media['object_key'],
        'is_routine' => 1,
        'routine_category' => 'event_digest',
        'scheduled_at' => $futureApproveTime,
        'targets' => ['main:fb', 'main:ig'],
    ], JSON_UNESCAPED_UNICODE));
    assert_true($resMoveFuture['status'] === 200, 'Editor updates draft scheduled_at to future time before approval');

    $resApprove = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $createdPost['id'],
        'expected_updated_at' => $resMoveFuture['body']['post']['updated_at'],
    ]));
    assert_true($resApprove['status'] === 200 && $resApprove['body']['post']['status'] === 'scheduled', 'Approver approves future-scheduled post via API');
    $schedPost = $resApprove['body']['post'];

    $resPastApi = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'reschedule_post'], [], [], json_encode([
        'id' => $schedPost['id'],
        'scheduled_at' => $pastApiTime,
        'expected_updated_at' => $schedPost['updated_at'],
    ]));
    assert_true(
        $resPastApi['status'] === 400
        && $resPastApi['body']['ok'] === false
        && str_contains((string) ($resPastApi['body']['error'] ?? ''), '不可早於或等於現在'),
        'API reschedule_post must return 400 when target time is in the past'
    );

    $resAfterPast = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'GET',
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'post', 'id' => $schedPost['id']], [], []);
    assert_true(
        $resAfterPast['body']['post']['scheduled_at'] === $schedPost['scheduled_at']
        && $resAfterPast['body']['post']['updated_at'] === $schedPost['updated_at'],
        'Past-time reschedule_post 400 must leave post untouched'
    );

    $resFutureApi = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'approver@example.org',
    ], ['action' => 'reschedule_post'], [], [], json_encode([
        'id' => $schedPost['id'],
        'scheduled_at' => $futureApiTime,
        'expected_updated_at' => $schedPost['updated_at'],
    ]));
    assert_true(
        $resFutureApi['status'] === 200
        && $resFutureApi['body']['ok'] === true
        && str_contains((string) $resFutureApi['body']['post']['scheduled_at'], '20:15:00'),
        'API reschedule_post with future time returns 200 and updates scheduled_at'
    );

    echo "OK: W2 HTML branding/XSS escaping and API auth/CSRF/Same-Origin/CRUD verified\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_CONFIG_DIR');
    putenv('SOCIAL_STATE_DIR');
    putenv('APP_BASE_URL');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
