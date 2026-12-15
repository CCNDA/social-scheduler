<?php
declare(strict_types=1);

/**
 * Built-in HTML escaping, external theme CSS rendering, and CSRF / Same-Origin guards.
 * Zero external dependencies.
 */

function h(string $value): string
{
    return htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function social_sanitize_font_family(string $font): string
{
    $clean = trim($font);
    if ($clean === '' || preg_match('/[{};<>\\\\]/', $clean)) {
        return "'Lato', 'Microsoft JhengHei', 'PingFang TC', sans-serif";
    }
    return $clean;
}

/**
 * Render `<style>` block binding `site.json` theme tokens to CSS custom properties.
 *
 * @param array<string, mixed> $site
 */
function social_render_theme_css(array $site): string
{
    $t = $site['theme'] ?? [];
    $map = [
        '--brand' => $t['brand'] ?? '#1d5fa7',
        '--brand-hover' => $t['brand_hover'] ?? '#154982',
        '--brand-tint' => $t['brand_tint'] ?? '#eef4fb',
        '--ink' => $t['ink'] ?? '#313131',
        '--muted' => $t['muted'] ?? '#4a4a4a',
        '--bg' => $t['bg'] ?? '#f2f2f2',
        '--card' => $t['card'] ?? '#ffffff',
        '--line' => $t['line'] ?? '#d9dee5',
        '--accent' => $t['accent'] ?? '#c05530',
        '--danger' => $t['danger'] ?? '#b20000',
        '--ok' => $t['ok'] ?? '#627d47',
    ];

    $lines = [];
    foreach ($map as $cssVar => $hex) {
        if (!is_string($hex) || !preg_match('/^#[0-9a-fA-F]{6}$/', $hex)) {
            continue;
        }
        $lines[] = "  {$cssVar}: {$hex};";
    }
    $font = social_sanitize_font_family((string) ($t['font_sans'] ?? ''));
    $lines[] = "  --font-sans: {$font};";

    return "<style>\n:root {\n" . implode("\n", $lines) . "\n}\n</style>";
}

function social_ensure_session(): void
{
    if (session_status() === PHP_SESSION_ACTIVE || headers_sent()) {
        return;
    }
    $isHttps = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off')
        || (($_SERVER['HTTP_X_FORWARDED_PROTO'] ?? '') === 'https');

    session_set_cookie_params([
        'lifetime' => 0,
        'path' => '/',
        'secure' => $isHttps,
        'httponly' => true,
        'samesite' => 'Lax',
    ]);
    session_name('SOCIAL_SCHEDULER_SID');
    @session_start();
}

function social_csrf_token(): string
{
    social_ensure_session();
    if (empty($_SESSION['social_csrf_token']) || !is_string($_SESSION['social_csrf_token'])) {
        $_SESSION['social_csrf_token'] = bin2hex(random_bytes(32));
    }
    return $_SESSION['social_csrf_token'];
}

function social_verify_csrf_token(string $provided): bool
{
    social_ensure_session();
    $expected = $_SESSION['social_csrf_token'] ?? '';
    if (!is_string($expected) || $expected === '' || $provided === '') {
        return false;
    }
    return hash_equals($expected, $provided);
}

/**
 * Verify that a state-changing HTTP request originates from the same origin
 * (`Origin` or `Referer` matches `APP_BASE_URL` or current `HTTP_HOST`).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $server
 */
function social_verify_same_origin(array $config, array $server): bool
{
    $origin = trim((string) ($server['HTTP_ORIGIN'] ?? ''));
    $referer = trim((string) ($server['HTTP_REFERER'] ?? ''));
    $candidate = $origin !== '' ? $origin : $referer;

    if ($candidate === '') {
        return false;
    }

    $parsed = parse_url($candidate);
    if (!is_array($parsed) || empty($parsed['host']) || empty($parsed['scheme'])) {
        return false;
    }

    $candHost = strtolower((string) $parsed['host']);
    $candPort = isset($parsed['port']) ? (int) $parsed['port'] : null;
    $candScheme = strtolower((string) $parsed['scheme']);

    $allowedHosts = [];
    $baseUrl = (string) ($config['app_base_url'] ?? '');
    if ($baseUrl !== '') {
        $bp = parse_url($baseUrl);
        if (is_array($bp) && !empty($bp['host'])) {
            $allowedHosts[] = [
                'scheme' => strtolower((string) ($bp['scheme'] ?? 'https')),
                'host' => strtolower((string) $bp['host']),
                'port' => isset($bp['port']) ? (int) $bp['port'] : null,
            ];
        }
    }

    $httpHost = trim((string) ($server['HTTP_HOST'] ?? ''));
    if ($httpHost !== '') {
        $isHttps = (!empty($server['HTTPS']) && $server['HTTPS'] !== 'off')
            || (strtolower((string) ($server['HTTP_X_FORWARDED_PROTO'] ?? '')) === 'https');
        $hp = parse_url(($isHttps ? 'https://' : 'http://') . $httpHost);
        if (is_array($hp) && !empty($hp['host'])) {
            $allowedHosts[] = [
                'scheme' => strtolower((string) ($hp['scheme'] ?? 'http')),
                'host' => strtolower((string) $hp['host']),
                'port' => isset($hp['port']) ? (int) $hp['port'] : null,
            ];
        }
    }

    foreach ($allowedHosts as $allow) {
        if ($candHost === $allow['host']
            && $candPort === $allow['port']
            && $candScheme === $allow['scheme']
        ) {
            return true;
        }
    }

    return false;
}

function social_render_error_page(string $title, string $message, int $statusCode = 500): void
{
    if (!headers_sent()) {
        http_response_code($statusCode);
        header('Content-Type: text/html; charset=utf-8');
        header('X-Content-Type-Options: nosniff');
    }
    echo '<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">';
    echo '<meta name="viewport" content="width=device-width, initial-scale=1">';
    echo '<title>' . h($title) . '</title>';
    echo '<style>body{font-family:sans-serif;background:#f2f2f2;color:#313131;margin:0;padding:24px;}';
    echo '.box{max-width:640px;margin:40px auto;background:#fff;border:1px solid #d9dee5;border-radius:12px;padding:24px;}';
    echo 'h1{margin:0 0 12px;font-size:20px;color:#b20000;}p{margin:0;line-height:1.6;white-space:pre-wrap;}</style>';
    echo '</head><body><main class="box"><h1>' . h($title) . '</h1><p>' . h($message) . '</p></main></body></html>';
}
