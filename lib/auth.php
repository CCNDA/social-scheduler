<?php
declare(strict_types=1);

/**
 * Identity resolution and RBAC guard based solely on external SSO/Zero-Trust Email header.
 *
 * Service tokens (missing email header) are strictly denied write and approve access (HTTP 403).
 */

class SocialAuthException extends RuntimeException
{
}

/**
 * Resolve the authenticated user and role from server headers and `roles.json`.
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed>|null $server
 * @return array<string, mixed>
 */
function social_resolve_user(array $config, ?array $server = null): array
{
    $srv = $server ?? $_SERVER;
    $headerName = (string) ($config['auth']['email_header'] ?? 'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL');
    $allowedDomain = strtolower(trim((string) ($config['auth']['allowed_domain'] ?? '')));

    $rawEmail = '';
    if ($headerName !== '' && isset($srv[$headerName]) && is_string($srv[$headerName])) {
        $rawEmail = $srv[$headerName];
    }

    $isDevFallback = false;
    if (trim($rawEmail) === ''
        && ($config['app_env'] ?? 'production') === 'local'
        && !empty($config['auth']['dev_auth_email'])
    ) {
        $rawEmail = (string) $config['auth']['dev_auth_email'];
        $isDevFallback = true;
    }

    $email = strtolower(trim($rawEmail));
    if ($email === '') {
        return [
            'authenticated' => false,
            'email' => '',
            'role' => 'service_token',
            'display_role' => '未提供使用者信箱（服務權杖／未登入）',
            'is_dev_fallback' => false,
            'can_view' => false,
            'can_write' => false,
            'can_self_approve_routine' => false,
            'can_approve_nonroutine' => false,
        ];
    }

    if (filter_var($email, FILTER_VALIDATE_EMAIL) === false) {
        return [
            'authenticated' => false,
            'email' => '',
            'role' => 'unauthorized',
            'display_role' => '無效的使用者信箱格式',
            'is_dev_fallback' => false,
            'can_view' => false,
            'can_write' => false,
            'can_self_approve_routine' => false,
            'can_approve_nonroutine' => false,
        ];
    }

    if ($allowedDomain !== '') {
        $atPos = strrpos($email, '@');
        $domain = $atPos !== false ? substr($email, $atPos + 1) : '';
        if ($domain !== $allowedDomain) {
            return [
                'authenticated' => false,
                'email' => $email,
                'role' => 'unauthorized',
                'display_role' => '非允許的組織網域',
                'is_dev_fallback' => false,
                'can_view' => false,
                'can_write' => false,
                'can_self_approve_routine' => false,
                'can_approve_nonroutine' => false,
            ];
        }
    }

    $rolesCfg = $config['roles'];
    $approvers = $rolesCfg['roles']['approvers'] ?? [];
    $editors = $rolesCfg['roles']['editors'] ?? [];
    $allowSelfRoutine = (bool) ($rolesCfg['allow_editor_routine_self_approve'] ?? true);

    if (in_array($email, $approvers, true)) {
        $role = 'approver';
        $displayRole = (string) ($rolesCfg['approver_display_name'] ?? '主管核可人');
    } elseif (in_array($email, $editors, true)) {
        $role = 'editor';
        $displayRole = (string) ($rolesCfg['editor_display_name'] ?? '社群編輯');
    } else {
        $role = (string) ($rolesCfg['default_authenticated_role'] ?? 'viewer');
        $displayRole = $role === 'viewer' ? '唯讀成員' : $role;
    }

    $canWrite = in_array($role, ['approver', 'editor'], true);
    $canApproveNonRoutine = ($role === 'approver');
    $canSelfApproveRoutine = ($role === 'approver') || ($role === 'editor' && $allowSelfRoutine);

    return [
        'authenticated' => true,
        'email' => $email,
        'role' => $role,
        'display_role' => $displayRole,
        'is_dev_fallback' => $isDevFallback,
        'can_view' => true,
        'can_write' => $canWrite,
        'can_self_approve_routine' => $canSelfApproveRoutine,
        'can_approve_nonroutine' => $canApproveNonRoutine,
    ];
}

/**
 * Enforce required capability (`view`, `write`, `approve_nonroutine`, `self_approve_routine`).
 *
 * @param array<string, mixed> $user
 */
function social_require_capability(array $user, string $capability): void
{
    $allowed = match ($capability) {
        'view' => !empty($user['can_view']),
        'write' => !empty($user['can_write']),
        'self_approve_routine' => !empty($user['can_self_approve_routine']),
        'approve_nonroutine' => !empty($user['can_approve_nonroutine']),
        default => false,
    };

    if (!$allowed) {
        throw new SocialAuthException("Permission denied for capability: {$capability}");
    }
}
