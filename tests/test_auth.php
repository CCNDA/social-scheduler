<?php
declare(strict_types=1);

/**
 * W3 automated tests: complete RBAC permission matrix covering
 * approver / editor / viewer / service_token / unauthorized domain,
 * plus `allow_editor_routine_self_approve` toggle and HTTP 403 enforcement on all write endpoints.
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

$tmpRoot = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_auth_' . bin2hex(random_bytes(5));
$stateDir = $tmpRoot . DIRECTORY_SEPARATOR . 'state';
mkdir($stateDir, 0750, true);

try {
    putenv('SOCIAL_CONFIG_DIR');
    putenv("SOCIAL_STATE_DIR={$stateDir}");
    putenv('APP_BASE_URL=https://social.example.org');
    putenv('AUTH_ALLOWED_EMAIL_DOMAIN=example.org');
    putenv('MEDIA_STORAGE_DRIVER=local');

    $config = social_load_config();
    $pdo = social_open_db($config);

    // 1. Role resolution across all 5 identity classes
    $approver = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => '  APPROVER@EXAMPLE.ORG  ']);
    assert_true($approver['authenticated'] === true && $approver['role'] === 'approver', 'Approver normalized & resolved');
    assert_true($approver['can_view'] && $approver['can_write'] && $approver['can_self_approve_routine'] && $approver['can_approve_nonroutine'], 'Approver has full capabilities');

    $editor = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org']);
    assert_true($editor['authenticated'] === true && $editor['role'] === 'editor', 'Editor resolved');
    assert_true($editor['can_view'] && $editor['can_write'] && $editor['can_self_approve_routine'] && !$editor['can_approve_nonroutine'], 'Editor can write & self-approve routine, cannot approve non-routine');

    $viewer = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'someone@example.org']);
    assert_true($viewer['authenticated'] === true && $viewer['role'] === 'viewer', 'Unknown org email resolves to viewer');
    assert_true($viewer['can_view'] && !$viewer['can_write'] && !$viewer['can_self_approve_routine'] && !$viewer['can_approve_nonroutine'], 'Viewer is strictly read-only');

    $svc = social_resolve_user($config, []);
    assert_true($svc['authenticated'] === false && $svc['role'] === 'service_token', 'Missing email header resolves to service_token');
    assert_true(!$svc['can_view'] && !$svc['can_write'] && !$svc['can_approve_nonroutine'], 'Service token denied view/write/approve');

    $wrongDomain = social_resolve_user($config, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@evil.org']);
    assert_true($wrongDomain['authenticated'] === false && $wrongDomain['role'] === 'unauthorized', 'External email domain rejected');

    // 2. Service token & viewer denied 403 across ALL state-changing API endpoints
    $csrf = social_csrf_token();
    $writeActions = ['save_post', 'submit_post', 'approve_post', 'reject_post', 'reschedule_post', 'cancel_post', 'retry_post', 'remove_image'];

    foreach ($writeActions as $act) {
        $rSvc = social_handle_api_request($config, $pdo, [
            'REQUEST_METHOD' => 'POST',
            'HTTP_ORIGIN' => 'https://social.example.org',
            'HTTP_X_CSRF_TOKEN' => $csrf,
        ], ['action' => $act], [], [], '{"id":1}');
        assert_true($rSvc['status'] === 403, "Service token must receive 403 on {$act}");

        $rViewer = social_handle_api_request($config, $pdo, [
            'REQUEST_METHOD' => 'POST',
            'HTTP_ORIGIN' => 'https://social.example.org',
            'HTTP_X_CSRF_TOKEN' => $csrf,
            'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'someone@example.org',
        ], ['action' => $act], [], [], '{"id":1}');
        assert_true($rViewer['status'] === 403, "Viewer must receive 403 on {$act}");
    }

    // 3. Editor denied 403 on approve_post (non-routine) and reject_post
    $created = social_create_post($pdo, $config, $editor, [
        'title' => '重要對外聲明',
        'body' => '非例行貼文必須主管核可。',
        'is_routine' => 0,
        'scheduled_at' => '2026-12-12 12:00',
        'targets' => ['events:fb'],
    ]);
    $pid = $created['post']['id'];

    // 權限檢查優先於版本檢查：編輯核可非例行貼文不論是否帶 expected_updated_at 皆應回 403
    $rEdApproveNoVer = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode(['id' => $pid]));
    assert_true($rEdApproveNoVer['status'] === 403, 'Editor must receive 403 when trying to approve non-routine post');

    $rEdApproveWithVer = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode([
        'id' => $pid,
        'expected_updated_at' => $created['post']['updated_at'],
    ]));
    assert_true($rEdApproveWithVer['status'] === 403, 'Editor must receive 403 when trying to approve non-routine post even with valid expected_updated_at');

    // 有權限自核的例行貼文若未帶 expected_updated_at 則回 409
    $createdRoutine = social_create_post($pdo, $config, $editor, [
        'title' => '例行聚會提醒',
        'body' => '例行貼文可由編輯自核，但須帶 expected_updated_at。',
        'is_routine' => 1,
        'routine_category' => 'reading_group',
        'scheduled_at' => '2026-12-13 12:00',
        'targets' => ['events:fb'],
    ]);
    $rEdRoutineNoVer = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'approve_post'], [], [], json_encode(['id' => $createdRoutine['post']['id']]));
    assert_true($rEdRoutineNoVer['status'] === 409, 'Editor self-approving routine post without expected_updated_at must receive 409');

    social_submit_post($pdo, $config, $editor, $pid);
    $rEdReject = social_handle_api_request($config, $pdo, [
        'REQUEST_METHOD' => 'POST',
        'HTTP_ORIGIN' => 'https://social.example.org',
        'HTTP_X_CSRF_TOKEN' => $csrf,
        'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org',
    ], ['action' => 'reject_post'], [], [], json_encode(['id' => $pid, 'reason' => 'editor cannot reject']));
    assert_true($rEdReject['status'] === 403, 'Editor must receive 403 on reject_post');

    // 4. allow_editor_routine_self_approve=false prevents editor self-approval
    $strictCfg = $config;
    $strictCfg['roles']['allow_editor_routine_self_approve'] = false;
    $strictEditor = social_resolve_user($strictCfg, ['HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL' => 'editor@example.org']);
    assert_true($strictEditor['can_self_approve_routine'] === false, 'Strict roles config disables editor routine self-approve');

    echo "OK: W3 RBAC matrix (approver/editor/viewer/service_token/domain) verified across all endpoints\n";
} finally {
    $pdo = null;
    putenv('SOCIAL_STATE_DIR');
    putenv('APP_BASE_URL');
    putenv('AUTH_ALLOWED_EMAIL_DOMAIN');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
