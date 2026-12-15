<?php
declare(strict_types=1);

/**
 * Controlled local-storage JPEG endpoint (active ONLY when MEDIA_STORAGE_DRIVER=local).
 *
 * Strictly validates object key format against `social/YYYYMMDD-<12hex>.jpg`
 * to prevent path traversal and requires authenticated viewer capability.
 */

require_once dirname(__DIR__) . '/lib/config.php';
require_once dirname(__DIR__) . '/lib/auth.php';
require_once dirname(__DIR__) . '/lib/media.php';

try {
    $config = social_load_config();
    if (($config['media']['driver'] ?? 'local') !== 'local') {
        http_response_code(404);
        exit;
    }

    $user = social_resolve_user($config, $_SERVER);
    social_require_capability($user, 'view');

    $key = trim((string) ($_GET['key'] ?? ''));
    $path = social_local_media_path($config, $key);
    if (!is_file($path) || !is_readable($path)) {
        http_response_code(404);
        exit;
    }

    header('Content-Type: image/jpeg');
    header('X-Content-Type-Options: nosniff');
    header('Cache-Control: private, max-age=3600');
    header('Content-Length: ' . (string) filesize($path));
    readfile($path);
} catch (SocialAuthException) {
    http_response_code(403);
} catch (SocialMediaException) {
    http_response_code(400);
} catch (Throwable) {
    http_response_code(500);
}
