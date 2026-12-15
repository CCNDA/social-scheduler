<?php
declare(strict_types=1);

/**
 * W2 automated tests: external config injection, schema_version enforcement,
 * GD image verification & clean JPEG re-encoding, and S3 SigV4 / local storage guards.
 */

require_once dirname(__DIR__) . '/lib/config.php';
require_once dirname(__DIR__) . '/lib/html.php';
require_once dirname(__DIR__) . '/lib/media.php';

function assert_true(bool $cond, string $msg): void
{
    if (!$cond) {
        fwrite(STDERR, "FAIL: {$msg}\n");
        exit(1);
    }
}

/**
 * Inject a minimal valid EXIF APP1 segment containing only IFD0 Orientation (tag 0x0112) into a JPEG.
 */
function inject_jpeg_exif_orientation(string $jpegBytes, int $orientation): string
{
    assert_true(str_starts_with($jpegBytes, "\xFF\xD8"), 'Input must start with JPEG SOI');
    // Little-endian TIFF header + IFD0 with 1 entry (Tag 0x0112 Orientation, SHORT, count=1, value=$orientation)
    $tiff = "II"
        . pack('v', 42)
        . pack('V', 8)
        . pack('v', 1)
        . pack('vvVv', 0x0112, 3, 1, $orientation)
        . pack('v', 0)
        . pack('V', 0);
    $payload = "Exif\x00\x00" . $tiff;
    $app1 = "\xFF\xE1" . pack('n', strlen($payload) + 2) . $payload;
    return "\xFF\xD8" . $app1 . substr($jpegBytes, 2);
}

function remove_tree(string $dir): void
{
    if (!is_dir($dir)) {
        return;
    }
    $items = scandir($dir);
    if ($items === false) {
        return;
    }
    foreach ($items as $it) {
        if ($it === '.' || $it === '..') {
            continue;
        }
        $p = $dir . DIRECTORY_SEPARATOR . $it;
        if (is_dir($p)) {
            remove_tree($p);
        } else {
            @unlink($p);
        }
    }
    @rmdir($dir);
}

$tmpRoot = sys_get_temp_dir() . DIRECTORY_SEPARATOR . 'social_cfg_media_' . bin2hex(random_bytes(5));
$cfgDir = $tmpRoot . DIRECTORY_SEPARATOR . 'config';
$stateDir = $tmpRoot . DIRECTORY_SEPARATOR . 'state';
mkdir($cfgDir, 0750, true);
mkdir($stateDir, 0750, true);

try {
    // 1. Custom external brand & channels via SOCIAL_CONFIG_DIR (zero core edits)
    file_put_contents($cfgDir . '/site.json', json_encode([
        'schema_version' => 1,
        'org_name' => 'Custom Brand Org',
        'org_short_name' => 'CB',
        'app_title' => '自訂社群工作台',
        'theme' => [
            'brand' => '#0366e7',
            'ink' => '#313131',
            'muted' => '#4a4a4a',
            'bg' => '#f2f2f2',
            'card' => '#ffffff',
            'danger' => '#b20000',
            'ok' => '#627d47',
        ],
        'quick_publish_times' => ['08:30', '20:00'],
    ], JSON_UNESCAPED_UNICODE));

    copy(dirname(__DIR__) . '/config/channels.example.json', $cfgDir . '/channels.json');
    copy(dirname(__DIR__) . '/config/roles.example.json', $cfgDir . '/roles.json');

    putenv("SOCIAL_CONFIG_DIR={$cfgDir}");
    putenv("SOCIAL_STATE_DIR={$stateDir}");
    putenv('MEDIA_STORAGE_DRIVER=local');

    $config = social_load_config();
    assert_true($config['site']['org_name'] === 'Custom Brand Org', 'Custom org_name loaded from SOCIAL_CONFIG_DIR');
    assert_true($config['site']['theme']['brand'] === '#0366e7', 'Custom brand hex loaded');
    assert_true($config['using_examples'] === [], 'No example fallback when SOCIAL_CONFIG_DIR is set');

    $css = social_render_theme_css($config['site']);
    assert_true(str_contains($css, '--brand: #0366e7;'), 'Theme CSS outputs custom --brand token');

    // 2. Incompatible schema_version must throw explicit error (never silently fail)
    file_put_contents($cfgDir . '/site.json', json_encode([
        'schema_version' => 99,
        'org_name' => 'Bad Version Org',
        'app_title' => 'Bad',
        'theme' => ['brand' => '#0366e7', 'ink' => '#313131', 'muted' => '#4a4a4a', 'bg' => '#f2f2f2', 'card' => '#ffffff', 'danger' => '#b20000', 'ok' => '#627d47'],
    ]));
    $badVerThrown = false;
    try {
        social_load_config();
    } catch (RuntimeException $e) {
        $badVerThrown = str_contains($e->getMessage(), 'Incompatible schema_version');
    }
    assert_true($badVerThrown, 'Incompatible schema_version must raise RuntimeException');

    // 3. CSS injection in hex color must throw
    file_put_contents($cfgDir . '/site.json', json_encode([
        'schema_version' => 1,
        'org_name' => 'Inject Org',
        'app_title' => 'Bad Color',
        'theme' => ['brand' => '#0366e7;body{display:none}', 'ink' => '#313131', 'muted' => '#4a4a4a', 'bg' => '#f2f2f2', 'card' => '#ffffff', 'danger' => '#b20000', 'ok' => '#627d47'],
    ]));
    $badColorThrown = false;
    try {
        social_load_config();
    } catch (RuntimeException $e) {
        $badColorThrown = str_contains($e->getMessage(), 'invalid hex color');
    }
    assert_true($badColorThrown, 'Invalid hex color must be rejected');

    // Restore valid site.json for media tests
    copy(dirname(__DIR__) . '/config/site.example.json', $cfgDir . '/site.json');
    $config = social_load_config();

    // 4. GD re-encode PNG with alpha channel -> clean baseline JPEG
    $im = imagecreatetruecolor(120, 80);
    imagesavealpha($im, true);
    $trans = imagecolorallocatealpha($im, 0, 0, 0, 127);
    imagefill($im, 0, 0, $trans);
    $blue = imagecolorallocate($im, 3, 102, 231);
    imagefilledrectangle($im, 20, 20, 100, 60, $blue);
    ob_start();
    imagepng($im);
    $pngBytes = (string) ob_get_clean();
    unset($im);

    $stored = social_store_uploaded_image($config, $pngBytes);
    assert_true(preg_match('#^social/\d{8}-[0-9a-f]{12}\.jpg$#', $stored['object_key']) === 1, 'Object key matches random .jpg pattern');
    assert_true($stored['width'] === 120 && $stored['height'] === 80, 'Stored JPEG preserves dimensions');
    $localFile = social_local_media_path($config, $stored['object_key']);
    assert_true(is_file($localFile), 'Stored local JPEG exists on disk');
    $savedBytes = (string) file_get_contents($localFile);
    $savedInfo = getimagesizefromstring($savedBytes);
    assert_true($savedInfo !== false && $savedInfo[2] === IMAGETYPE_JPEG, 'Saved file is true JPEG');

    // 5. Oversized image scales proportionally to max_dimension=2048
    $big = imagecreatetruecolor(2400, 1200);
    ob_start();
    imagejpeg($big, null, 70);
    $bigJpg = (string) ob_get_clean();
    unset($big);
    $scaled = social_reencode_to_clean_jpeg($bigJpg, 8388608, 2048);
    assert_true($scaled['width'] === 2048 && $scaled['height'] === 1024, 'Oversized image scaled cleanly to 2048x1024');

    // 6. Fake image bytes rejected
    $fakeBlocked = false;
    try {
        social_reencode_to_clean_jpeg('<?php echo "not an image"; ?>');
    } catch (SocialMediaException) {
        $fakeBlocked = true;
    }
    assert_true($fakeBlocked, 'Non-image payload must be rejected');

    // 7. Oversized byte payload (> maxBytes) rejected
    $tooBigBlocked = false;
    try {
        social_reencode_to_clean_jpeg(str_repeat('A', 200), 100);
    } catch (SocialMediaException) {
        $tooBigBlocked = true;
    }
    assert_true($tooBigBlocked, 'Payload exceeding maxBytes must be rejected');

    // 8. Path traversal object key rejected & valid delete works
    assert_true(!social_is_valid_object_key('social/../../etc/passwd.jpg', 'social/'), 'Traversal object key rejected');
    assert_true(social_delete_stored_image($config, $stored['object_key']), 'Stored image deleted cleanly');
    assert_true(!is_file($localFile), 'Deleted image no longer exists on disk');

    // 9. EXIF Orientation auto-rotation (6 = 90° CW, 8 = 90° CCW, 3 = 180°, 2 = H-flip) BEFORE scaling
    $oriIm = imagecreatetruecolor(40, 20);
    $white = imagecolorallocate($oriIm, 255, 255, 255);
    $red = imagecolorallocate($oriIm, 230, 20, 20);
    imagefilledrectangle($oriIm, 0, 0, 39, 19, $white);
    // Mark stored top-left quadrant red so pixel coordinates prove true rotation direction
    imagefilledrectangle($oriIm, 0, 0, 11, 9, $red);
    ob_start();
    imagejpeg($oriIm, null, 95);
    $baseOriJpg = (string) ob_get_clean();
    unset($oriIm);

    $isRedPixel = static function (string $jpegBytes, int $x, int $y): bool {
        $imChk = imagecreatefromstring($jpegBytes);
        if ($imChk === false) {
            return false;
        }
        $rgb = imagecolorat($imChk, $x, $y);
        unset($imChk);
        $r = ($rgb >> 16) & 0xFF;
        $g = ($rgb >> 8) & 0xFF;
        $b = $rgb & 0xFF;
        return ($r > 180 && $g < 80 && $b < 80);
    };

    // Orientation 6 (90° CW): 40x20 -> 20x40, stored top-left moves to top-right (x=15, y=4)
    $rot6 = social_reencode_to_clean_jpeg(inject_jpeg_exif_orientation($baseOriJpg, 6));
    assert_true($rot6['width'] === 20 && $rot6['height'] === 40, 'EXIF Orientation=6 rotates 40x20 JPEG to 20x40');
    assert_true($isRedPixel($rot6['jpeg_bytes'], 15, 4), 'EXIF Orientation=6 moves top-left red marker to top-right');
    assert_true(social_read_jpeg_orientation($rot6['jpeg_bytes']) === 1, 'Re-encoded JPEG strips EXIF Orientation metadata');

    // Orientation 8 (90° CCW): 40x20 -> 20x40, stored top-left moves to bottom-left (x=4, y=35)
    $rot8 = social_reencode_to_clean_jpeg(inject_jpeg_exif_orientation($baseOriJpg, 8));
    assert_true($rot8['width'] === 20 && $rot8['height'] === 40, 'EXIF Orientation=8 rotates 40x20 JPEG to 20x40');
    assert_true($isRedPixel($rot8['jpeg_bytes'], 4, 35), 'EXIF Orientation=8 moves top-left red marker to bottom-left');

    // Orientation 3 (180°): 40x20 -> 40x20, stored top-left moves to bottom-right (x=35, y=15)
    $rot3 = social_reencode_to_clean_jpeg(inject_jpeg_exif_orientation($baseOriJpg, 3));
    assert_true($rot3['width'] === 40 && $rot3['height'] === 20, 'EXIF Orientation=3 preserves 40x20 dimensions');
    assert_true($isRedPixel($rot3['jpeg_bytes'], 35, 15), 'EXIF Orientation=3 moves top-left red marker to bottom-right');

    // Orientation 2 (horizontal flip): 40x20 -> 40x20, stored top-left moves to top-right (x=35, y=4)
    $rot2 = social_reencode_to_clean_jpeg(inject_jpeg_exif_orientation($baseOriJpg, 2));
    assert_true($rot2['width'] === 40 && $rot2['height'] === 20, 'EXIF Orientation=2 preserves 40x20 dimensions');
    assert_true($isRedPixel($rot2['jpeg_bytes'], 35, 4), 'EXIF Orientation=2 mirrors top-left red marker to top-right');

    // Orientation 6 + maxDimension scaling: 200x100 rotated to 100x200 then scaled to 40x80
    $oriBig = imagecreatetruecolor(200, 100);
    ob_start();
    imagejpeg($oriBig, null, 85);
    $oriBigJpg = (string) ob_get_clean();
    unset($oriBig);
    $rot6Scaled = social_reencode_to_clean_jpeg(inject_jpeg_exif_orientation($oriBigJpg, 6), 8388608, 80);
    assert_true($rot6Scaled['width'] === 40 && $rot6Scaled['height'] === 80, 'Orientation=6 rotates BEFORE scaling to maxDimension');

    // 10. Total pixel count cap blocks oversized-pixel images before GD decode
    $pixelCapBlocked = false;
    try {
        social_reencode_to_clean_jpeg($baseOriJpg, 8388608, 2048, 500);
    } catch (SocialMediaException $e) {
        $pixelCapBlocked = str_contains($e->getMessage(), '總像素超過上限');
    }
    assert_true($pixelCapBlocked, 'Images exceeding maxPixels cap must be rejected');

    // 11. S3/R2 SigV4 signing produces well-formed headers
    $signed = social_s3_sign_request([
        'endpoint' => 'https://example-acct.r2.cloudflarestorage.com',
        'bucket' => 'demo-bucket',
        'region' => 'auto',
        'access_key_id' => 'AKIAEXAMPLE',
        'secret_access_key' => 'SECRETEXAMPLE',
    ], 'PUT', 'social/20261208-a1b2c3d4e5f6.jpg', 'jpegdata', 'image/jpeg', 1796745600);
    assert_true(
        $signed['url'] === 'https://example-acct.r2.cloudflarestorage.com/demo-bucket/social/20261208-a1b2c3d4e5f6.jpg',
        'S3 path-style URL formatted correctly'
    );
    $authLine = $signed['headers'][0] ?? '';
    assert_true(
        str_starts_with($authLine, 'Authorization: AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/')
        && str_contains($authLine, '/auto/s3/aws4_request, SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, Signature='),
        'AWS SigV4 Authorization header well-formed'
    );

    echo "OK: external config injection, schema_version guard, EXIF orientation, pixel cap, GD JPEG re-encoding, and storage guards verified\n";
} finally {
    putenv('SOCIAL_CONFIG_DIR');
    putenv('SOCIAL_STATE_DIR');
    putenv('MEDIA_STORAGE_DRIVER');
    remove_tree($tmpRoot);
}
