<?php
declare(strict_types=1);

/**
 * Configuration loader and validator for Social Scheduler.
 *
 * Loads `.env` and external JSON configs (`site.json`, `channels.json`, `roles.json`)
 * from `SOCIAL_CONFIG_DIR` (or `config/local/` with fallback to `config/*.example.json`
 * when `SOCIAL_CONFIG_DIR` is not explicitly set). Enforces `schema_version = 1`
 * and fails explicitly on invalid or incompatible config files.
 */

const SOCIAL_SUPPORTED_SCHEMA_VERSION = 1;

function social_repo_root(): string
{
    return dirname(__DIR__);
}

/**
 * Parse a simple `.env` file into a key => value array without mutating process env.
 *
 * @return array<string, string>
 */
function social_parse_dotenv(string $path): array
{
    if (!is_file($path) || !is_readable($path)) {
        return [];
    }

    $lines = file($path, FILE_IGNORE_NEW_LINES);
    if ($lines === false) {
        return [];
    }

    $result = [];
    foreach ($lines as $rawLine) {
        $line = trim($rawLine);
        if ($line === '' || str_starts_with($line, '#')) {
            continue;
        }
        $eqPos = strpos($line, '=');
        if ($eqPos === false) {
            continue;
        }
        $key = trim(substr($line, 0, $eqPos));
        if ($key === '' || !preg_match('/^[A-Z0-9_]+$/', $key)) {
            continue;
        }
        $val = trim(substr($line, $eqPos + 1));
        if (strlen($val) >= 2) {
            $first = $val[0];
            $last = $val[strlen($val) - 1];
            if (($first === '"' && $last === '"') || ($first === "'" && $last === "'")) {
                $val = substr($val, 1, -1);
            }
        }
        $result[$key] = $val;
    }

    return $result;
}

/**
 * Resolve an environment variable with precedence: process env > $_SERVER > $_ENV > .env > default.
 *
 * @param array<string, string> $dotenv
 */
function social_env(string $key, string $default = '', array $dotenv = []): string
{
    $val = getenv($key);
    if ($val !== false) {
        return (string) $val;
    }
    if (isset($_SERVER[$key]) && is_string($_SERVER[$key])) {
        return $_SERVER[$key];
    }
    if (isset($_ENV[$key]) && is_string($_ENV[$key])) {
        return $_ENV[$key];
    }
    if (array_key_exists($key, $dotenv)) {
        return $dotenv[$key];
    }
    return $default;
}

/**
 * Read and decode a JSON config file, throwing an explicit RuntimeException on any error.
 *
 * @return array<string, mixed>
 */
function social_read_json_file(string $path, string $label): array
{
    if (!is_file($path) || !is_readable($path)) {
        throw new RuntimeException("Missing or unreadable {$label} config file: {$path}");
    }
    $raw = file_get_contents($path);
    if ($raw === false) {
        throw new RuntimeException("Failed to read {$label} config file: {$path}");
    }
    try {
        $decoded = json_decode($raw, true, 512, JSON_THROW_ON_ERROR);
    } catch (JsonException $e) {
        throw new RuntimeException("Invalid JSON in {$label} ({$path}): " . $e->getMessage(), 0, $e);
    }
    if (!is_array($decoded)) {
        throw new RuntimeException("Top-level JSON in {$label} ({$path}) must be an object");
    }
    $ver = $decoded['schema_version'] ?? null;
    if ($ver !== SOCIAL_SUPPORTED_SCHEMA_VERSION) {
        $verText = is_scalar($ver) ? (string) $ver : gettype($ver);
        throw new RuntimeException(
            "Incompatible schema_version in {$label} ({$path}): expected "
            . SOCIAL_SUPPORTED_SCHEMA_VERSION . ", got {$verText}"
        );
    }
    return $decoded;
}

/**
 * Resolve path for one of the three config files (`site`, `channels`, `roles`).
 *
 * @return array{path: string, is_example: bool}
 */
function social_resolve_config_file(string $name, string $explicitDir, string $repoRoot): array
{
    if ($explicitDir !== '') {
        return [
            'path' => rtrim($explicitDir, "/\\") . DIRECTORY_SEPARATOR . "{$name}.json",
            'is_example' => false,
        ];
    }

    $localPath = $repoRoot . DIRECTORY_SEPARATOR . 'config' . DIRECTORY_SEPARATOR . 'local' . DIRECTORY_SEPARATOR . "{$name}.json";
    if (is_file($localPath)) {
        return ['path' => $localPath, 'is_example' => false];
    }

    $examplePath = $repoRoot . DIRECTORY_SEPARATOR . 'config' . DIRECTORY_SEPARATOR . "{$name}.example.json";
    return ['path' => $examplePath, 'is_example' => true];
}

/**
 * Validate `site.json`.
 *
 * @param array<string, mixed> $site
 * @return array<string, mixed>
 */
function social_validate_site_config(array $site): array
{
    foreach (['org_name', 'app_title'] as $req) {
        if (!isset($site[$req]) || !is_string($site[$req]) || trim($site[$req]) === '') {
            throw new RuntimeException("site.json missing required non-empty string field: {$req}");
        }
    }
    if (!isset($site['theme']) || !is_array($site['theme'])) {
        throw new RuntimeException('site.json missing required object field: theme');
    }

    $defaults = [
        'brand' => '#1d5fa7',
        'brand_hover' => '#154982',
        'brand_tint' => '#eef4fb',
        'ink' => '#313131',
        'muted' => '#4a4a4a',
        'bg' => '#f2f2f2',
        'card' => '#ffffff',
        'line' => '#d9dee5',
        'accent' => '#c05530',
        'danger' => '#b20000',
        'ok' => '#627d47',
    ];
    $requiredColors = ['brand', 'ink', 'muted', 'bg', 'card', 'danger', 'ok'];
    $theme = $site['theme'];
    $cleanTheme = [];

    foreach ($defaults as $k => $fallback) {
        if (!array_key_exists($k, $theme)) {
            if (in_array($k, $requiredColors, true)) {
                throw new RuntimeException("site.json missing required color theme.{$k}");
            }
            $cleanTheme[$k] = $fallback;
            continue;
        }
        $val = $theme[$k];
        if (!is_string($val) || !preg_match('/^#[0-9a-fA-F]{6}$/', $val)) {
            throw new RuntimeException("site.json invalid hex color for theme.{$k}");
        }
        $cleanTheme[$k] = strtolower($val);
    }

    $cleanTheme['font_sans'] = (isset($theme['font_sans']) && is_string($theme['font_sans']) && trim($theme['font_sans']) !== '')
        ? $theme['font_sans']
        : "'Lato', 'Microsoft JhengHei', 'PingFang TC', sans-serif";

    $quickTimes = ['09:00', '12:00', '19:00', '21:00'];
    if (isset($site['quick_publish_times'])) {
        if (!is_array($site['quick_publish_times'])) {
            throw new RuntimeException('site.json quick_publish_times must be an array');
        }
        $validatedTimes = [];
        foreach ($site['quick_publish_times'] as $t) {
            if (!is_string($t) || !preg_match('/^([01]\d|2[0-3]):[0-5]\d$/', $t)) {
                throw new RuntimeException('site.json quick_publish_times must contain HH:MM entries');
            }
            $validatedTimes[] = $t;
        }
        if ($validatedTimes !== []) {
            $quickTimes = $validatedTimes;
        }
    }

    $logoUrl = isset($site['logo_url']) && is_string($site['logo_url']) ? trim($site['logo_url']) : '';
    if ($logoUrl !== '' && !preg_match('#^https?://#i', $logoUrl) && !str_starts_with($logoUrl, '/')) {
        throw new RuntimeException('site.json logo_url must be an http(s) URL or root-relative path');
    }

    return [
        'schema_version' => SOCIAL_SUPPORTED_SCHEMA_VERSION,
        'org_name' => trim((string) $site['org_name']),
        'org_short_name' => trim((string) ($site['org_short_name'] ?? $site['org_name'])),
        'app_title' => trim((string) $site['app_title']),
        'app_subtitle' => trim((string) ($site['app_subtitle'] ?? '')),
        'logo_url' => $logoUrl,
        'footer_copyright' => trim((string) ($site['footer_copyright'] ?? '')),
        'footer_note' => trim((string) ($site['footer_note'] ?? '')),
        'language' => trim((string) ($site['language'] ?? 'zh-Hant')),
        'timezone' => trim((string) ($site['timezone'] ?? 'Asia/Taipei')),
        'theme' => $cleanTheme,
        'quick_publish_times' => $quickTimes,
    ];
}

/**
 * Validate `channels.json`.
 *
 * @param array<string, mixed> $raw
 * @return array{schema_version: int, channels: list<array<string, mixed>>, by_key: array<string, array<string, mixed>>}
 */
function social_validate_channels_config(array $raw): array
{
    if (!isset($raw['channels']) || !is_array($raw['channels']) || count($raw['channels']) === 0) {
        throw new RuntimeException('channels.json must contain a non-empty channels array');
    }
    $channels = [];
    $byKey = [];
    foreach ($raw['channels'] as $idx => $ch) {
        if (!is_array($ch)) {
            throw new RuntimeException("channels.json item #{$idx} must be an object");
        }
        $key = isset($ch['key']) && is_string($ch['key']) ? trim($ch['key']) : '';
        if ($key === '' || !preg_match('/^[a-z0-9_-]{1,32}$/', $key)) {
            throw new RuntimeException("channels.json item #{$idx} has invalid key");
        }
        if (isset($byKey[$key])) {
            throw new RuntimeException("channels.json duplicate channel key: {$key}");
        }
        $name = isset($ch['name']) && is_string($ch['name']) ? trim($ch['name']) : '';
        if ($name === '') {
            throw new RuntimeException("channels.json channel '{$key}' missing non-empty name");
        }
        if (!is_bool($ch['fb_enabled'] ?? null) || !is_bool($ch['ig_enabled'] ?? null)) {
            throw new RuntimeException("channels.json channel '{$key}' must define boolean fb_enabled and ig_enabled");
        }
        foreach (['threads_enabled', 'telegram_enabled', 'discord_enabled'] as $optBool) {
            if (array_key_exists($optBool, $ch) && !is_bool($ch[$optBool])) {
                throw new RuntimeException("channels.json channel '{$key}' {$optBool} must be boolean when provided");
            }
        }
        $entry = [
            'key' => $key,
            'name' => $name,
            'fb_page_id' => trim((string) ($ch['fb_page_id'] ?? '')),
            'fb_enabled' => $ch['fb_enabled'],
            'ig_enabled' => $ch['ig_enabled'],
            'ig_business_id' => trim((string) ($ch['ig_business_id'] ?? '')),
            'ig_username' => trim((string) ($ch['ig_username'] ?? '')),
            'threads_enabled' => (bool) ($ch['threads_enabled'] ?? false),
            'threads_user_id' => trim((string) ($ch['threads_user_id'] ?? '')),
            'threads_username' => trim((string) ($ch['threads_username'] ?? '')),
            'telegram_enabled' => (bool) ($ch['telegram_enabled'] ?? false),
            'telegram_chat_id' => trim((string) ($ch['telegram_chat_id'] ?? '')),
            'telegram_public_username' => ltrim(trim((string) ($ch['telegram_public_username'] ?? '')), '@'),
            'discord_enabled' => (bool) ($ch['discord_enabled'] ?? false),
            'discord_guild_id' => trim((string) ($ch['discord_guild_id'] ?? '')),
            'discord_channel_id' => trim((string) ($ch['discord_channel_id'] ?? '')),
            'discord_channel_name' => trim((string) ($ch['discord_channel_name'] ?? '')),
            'note' => trim((string) ($ch['note'] ?? '')),
        ];
        $channels[] = $entry;
        $byKey[$key] = $entry;
    }

    return [
        'schema_version' => SOCIAL_SUPPORTED_SCHEMA_VERSION,
        'channels' => $channels,
        'by_key' => $byKey,
    ];
}

/**
 * Validate `roles.json`.
 *
 * @param array<string, mixed> $raw
 * @return array<string, mixed>
 */
function social_validate_roles_config(array $raw): array
{
    if (($raw['service_token_policy'] ?? '') !== 'deny_write_and_approve') {
        throw new RuntimeException('roles.json service_token_policy must be "deny_write_and_approve"');
    }
    $rolesObj = $raw['roles'] ?? null;
    if (!is_array($rolesObj)) {
        throw new RuntimeException('roles.json missing roles object');
    }
    $normalizeEmails = static function ($list, string $field): array {
        if (!is_array($list)) {
            throw new RuntimeException("roles.json roles.{$field} must be an array");
        }
        $out = [];
        foreach ($list as $em) {
            if (!is_string($em)) {
                throw new RuntimeException("roles.json roles.{$field} entries must be strings");
            }
            $clean = strtolower(trim($em));
            if ($clean !== '') {
                $out[] = $clean;
            }
        }
        return array_values(array_unique($out));
    };

    $defaultRole = (string) ($raw['default_authenticated_role'] ?? 'viewer');
    if (!in_array($defaultRole, ['viewer', 'editor', 'approver'], true)) {
        throw new RuntimeException("roles.json invalid default_authenticated_role: {$defaultRole}");
    }

    $catsRaw = $raw['routine_categories'] ?? null;
    if (!is_array($catsRaw) || count($catsRaw) === 0) {
        throw new RuntimeException('roles.json must define a non-empty routine_categories array');
    }
    $categories = [];
    $categoriesByKey = [];
    foreach ($catsRaw as $idx => $cat) {
        if (!is_array($cat)) {
            throw new RuntimeException("roles.json routine_categories[{$idx}] must be an object");
        }
        $key = isset($cat['key']) && is_string($cat['key']) ? trim($cat['key']) : '';
        $label = isset($cat['label']) && is_string($cat['label']) ? trim($cat['label']) : '';
        if ($key === '' || !preg_match('/^[a-z0-9_-]{1,40}$/', $key) || $label === '') {
            throw new RuntimeException("roles.json routine_categories[{$idx}] requires valid key and label");
        }
        $categories[] = ['key' => $key, 'label' => $label];
        $categoriesByKey[$key] = $label;
    }

    return [
        'schema_version' => SOCIAL_SUPPORTED_SCHEMA_VERSION,
        'approver_display_name' => trim((string) ($raw['approver_display_name'] ?? '主管核可人')),
        'editor_display_name' => trim((string) ($raw['editor_display_name'] ?? '社群編輯')),
        'allow_editor_routine_self_approve' => (bool) ($raw['allow_editor_routine_self_approve'] ?? true),
        'roles' => [
            'approvers' => $normalizeEmails($rolesObj['approvers'] ?? [], 'approvers'),
            'editors' => $normalizeEmails($rolesObj['editors'] ?? [], 'editors'),
        ],
        'default_authenticated_role' => $defaultRole,
        'service_token_policy' => 'deny_write_and_approve',
        'routine_categories' => $categories,
        'routine_categories_by_key' => $categoriesByKey,
    ];
}

/**
 * Load full runtime configuration.
 *
 * @return array<string, mixed>
 */
function social_load_config(?string $repoRoot = null): array
{
    $root = $repoRoot ?? social_repo_root();
    $dotenv = social_parse_dotenv($root . DIRECTORY_SEPARATOR . '.env');

    $explicitConfigDir = trim(social_env('SOCIAL_CONFIG_DIR', '', $dotenv));
    $usingExamples = [];

    $siteRef = social_resolve_config_file('site', $explicitConfigDir, $root);
    $channelsRef = social_resolve_config_file('channels', $explicitConfigDir, $root);
    $rolesRef = social_resolve_config_file('roles', $explicitConfigDir, $root);

    foreach (['site' => $siteRef, 'channels' => $channelsRef, 'roles' => $rolesRef] as $k => $ref) {
        if ($ref['is_example']) {
            $usingExamples[] = $k;
        }
    }

    $site = social_validate_site_config(social_read_json_file($siteRef['path'], 'site'));
    $channels = social_validate_channels_config(social_read_json_file($channelsRef['path'], 'channels'));
    $roles = social_validate_roles_config(social_read_json_file($rolesRef['path'], 'roles'));

    $timezone = trim(social_env('APP_TIMEZONE', $site['timezone'], $dotenv));
    if ($timezone === '') {
        $timezone = 'Asia/Taipei';
    }
    try {
        new DateTimeZone($timezone);
    } catch (Exception $e) {
        throw new RuntimeException("Invalid APP_TIMEZONE: {$timezone}", 0, $e);
    }

    $stateDir = trim(social_env('SOCIAL_STATE_DIR', $root . DIRECTORY_SEPARATOR . 'state', $dotenv));
    $backupDir = trim(social_env('SOCIAL_BACKUP_DIR', rtrim($stateDir, "/\\") . DIRECTORY_SEPARATOR . 'backups', $dotenv));

    $mediaEndpoint = trim(social_env('MEDIA_STORAGE_ENDPOINT', '', $dotenv));
    $mediaBucket = trim(social_env('MEDIA_STORAGE_BUCKET', '', $dotenv));
    $mediaKeyId = trim(social_env('MEDIA_ACCESS_KEY_ID', '', $dotenv));
    $mediaSecret = trim(social_env('MEDIA_SECRET_ACCESS_KEY', '', $dotenv));
    $mediaPublicBase = rtrim(trim(social_env('MEDIA_PUBLIC_BASE_URL', '', $dotenv)), '/');
    $mediaPrefix = trim(social_env('MEDIA_STORAGE_PREFIX', 'social/', $dotenv));
    if ($mediaPrefix !== '' && !str_ends_with($mediaPrefix, '/')) {
        $mediaPrefix .= '/';
    }

    $driverEnv = strtolower(trim(social_env('MEDIA_STORAGE_DRIVER', '', $dotenv)));
    if ($driverEnv === 's3' || $driverEnv === 'local') {
        $mediaDriver = $driverEnv;
    } else {
        $hasS3Creds = $mediaEndpoint !== ''
            && !str_contains($mediaEndpoint, '<account-id>')
            && $mediaBucket !== ''
            && $mediaKeyId !== ''
            && $mediaSecret !== ''
            && $mediaPublicBase !== '';
        $mediaDriver = $hasS3Creds ? 's3' : 'local';
    }

    $versionFile = $root . DIRECTORY_SEPARATOR . 'VERSION';
    $version = is_file($versionFile) ? trim((string) file_get_contents($versionFile)) : '0.0.0';

    $rawSnapshotPath = trim(social_env('SOCIAL_WARROOM_SNAPSHOT_PATH', '', $dotenv));
    if ($rawSnapshotPath === '') {
        $warroomSnapshotPath = $root . DIRECTORY_SEPARATOR . 'data' . DIRECTORY_SEPARATOR . 'warroom_snapshot.json';
    } elseif (preg_match('#^(?:/|\\\\|[A-Za-z]:[/\\\\])#', $rawSnapshotPath) === 1) {
        $warroomSnapshotPath = $rawSnapshotPath;
    } else {
        $warroomSnapshotPath = $root . DIRECTORY_SEPARATOR . ltrim($rawSnapshotPath, "/\\");
    }

    return [
        'repo_root' => $root,
        'version' => $version,
        'app_env' => strtolower(trim(social_env('APP_ENV', 'production', $dotenv))),
        'app_base_url' => rtrim(trim(social_env('APP_BASE_URL', '', $dotenv)), '/'),
        'timezone' => $timezone,
        'state_dir' => $stateDir,
        'db_path' => rtrim($stateDir, "/\\") . DIRECTORY_SEPARATOR . 'social.sqlite',
        'backup_dir' => $backupDir,
        'warroom' => [
            'snapshot_path' => $warroomSnapshotPath,
            'stale_max_age_seconds' => 86400,
            'max_future_skew_seconds' => 300,
        ],
        'using_examples' => $usingExamples,
        'site' => $site,
        'channels' => $channels['channels'],
        'channels_by_key' => $channels['by_key'],
        'roles' => $roles,
        'auth' => [
            'email_header' => trim(social_env('AUTH_EMAIL_HEADER', 'HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL', $dotenv)),
            'allowed_domain' => strtolower(trim(social_env('AUTH_ALLOWED_EMAIL_DOMAIN', '', $dotenv))),
            'dev_auth_email' => strtolower(trim(social_env('DEV_AUTH_EMAIL', '', $dotenv))),
        ],
        'notifier' => [
            'driver' => strtolower(trim(social_env('NOTIFIER_DRIVER', 'none', $dotenv))),
            'target' => trim(social_env('NOTIFIER_TARGET', '', $dotenv)),
        ],
        'media' => [
            'driver' => $mediaDriver,
            'endpoint' => rtrim($mediaEndpoint, '/'),
            'bucket' => $mediaBucket,
            'prefix' => $mediaPrefix,
            'public_base_url' => $mediaPublicBase,
            'region' => trim(social_env('MEDIA_STORAGE_REGION', 'auto', $dotenv)),
            'access_key_id' => $mediaKeyId,
            'secret_access_key' => $mediaSecret,
            'max_bytes' => 8 * 1024 * 1024,
            'max_dimension' => 2048,
            'max_pixels' => 40_000_000,
        ],
    ];
}
