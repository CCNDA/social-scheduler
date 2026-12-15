<?php
declare(strict_types=1);

/**
 * Media processing and S3/R2 (or local test) object storage helper.
 *
 * - Validates true image bytes (JPEG / PNG / WebP only, max 8 MB).
 * - Re-encodes through PHP GD into a clean baseline `.jpg` (strips EXIF/metadata,
 *   flattens alpha onto white, scales down oversized dimensions safely).
 * - Generates unpredictable object keys (`{prefix}YYYYMMDD-<12hex>.jpg`).
 * - Supports zero-dependency AWS Signature V4 PUT/DELETE for R2/S3 and local fallback for tests.
 */

class SocialMediaException extends RuntimeException
{
}

/**
 * Validate object key format to prevent path traversal or arbitrary object deletion.
 */
function social_is_valid_object_key(string $objectKey, string $prefix = 'social/'): bool
{
    $normPrefix = $prefix;
    if ($normPrefix !== '' && !str_ends_with($normPrefix, '/')) {
        $normPrefix .= '/';
    }
    if (str_contains($objectKey, '..') || str_contains($objectKey, '\\') || str_contains($objectKey, "\0")) {
        return false;
    }
    $pattern = '#^' . preg_quote($normPrefix, '#') . '\d{8}-[0-9a-f]{12}\.jpg$#';
    return preg_match($pattern, $objectKey) === 1;
}

/**
 * Read EXIF Orientation tag (1..8) from JPEG bytes using exif_read_data over an in-memory stream.
 */
function social_read_jpeg_orientation(string $rawBytes): int
{
    if (!function_exists('exif_read_data')) {
        return 1;
    }
    $fp = @fopen('php://temp', 'r+b');
    if ($fp === false) {
        return 1;
    }
    try {
        fwrite($fp, $rawBytes);
        rewind($fp);
        $exif = @exif_read_data($fp, 'IFD0');
        if (!is_array($exif)) {
            return 1;
        }
        $ori = (int) ($exif['Orientation'] ?? 1);
        return ($ori >= 1 && $ori <= 8) ? $ori : 1;
    } finally {
        fclose($fp);
    }
}

/**
 * Normalize GD image orientation according to EXIF Orientation (1..8) before resizing.
 */
function social_apply_exif_orientation(GdImage $img, int $orientation): GdImage
{
    if ($orientation <= 1 || $orientation > 8) {
        return $img;
    }

    $rotate = static function (GdImage $src, float $angle): GdImage {
        $rot = imagerotate($src, $angle, 0);
        if ($rot === false) {
            throw new SocialMediaException('圖片依 EXIF 方向轉正失敗。');
        }
        if ($rot !== $src) {
            unset($src);
        }
        return $rot;
    };

    return match ($orientation) {
        2 => (static function (GdImage $src): GdImage {
            imageflip($src, IMG_FLIP_HORIZONTAL);
            return $src;
        })($img),
        3 => $rotate($img, 180.0),
        4 => (static function (GdImage $src): GdImage {
            imageflip($src, IMG_FLIP_VERTICAL);
            return $src;
        })($img),
        5 => (static function (GdImage $src) use ($rotate): GdImage {
            $rot = $rotate($src, -90.0);
            imageflip($rot, IMG_FLIP_HORIZONTAL);
            return $rot;
        })($img),
        6 => $rotate($img, -90.0),
        7 => (static function (GdImage $src) use ($rotate): GdImage {
            $rot = $rotate($src, 90.0);
            imageflip($rot, IMG_FLIP_HORIZONTAL);
            return $rot;
        })($img),
        8 => $rotate($img, 90.0),
        default => $img,
    };
}

/**
 * Derive authoritative public image URL from validated object key and active media driver.
 *
 * @param array<string, mixed> $config
 */
function social_build_image_public_url(array $config, string $objectKey): string
{
    if ($objectKey === '') {
        return '';
    }
    $mediaCfg = $config['media'] ?? [];
    $prefix = (string) ($mediaCfg['prefix'] ?? 'social/');
    if (!social_is_valid_object_key($objectKey, $prefix)) {
        throw new SocialMediaException('無效的圖片物件鍵值。');
    }
    $driver = (string) ($mediaCfg['driver'] ?? 'local');
    if ($driver === 's3') {
        $publicBase = rtrim((string) ($mediaCfg['public_base_url'] ?? ''), '/');
        if ($publicBase === '' || !preg_match('#^https://#i', $publicBase)) {
            throw new SocialMediaException('S3／R2 模式缺少有效的 MEDIA_PUBLIC_BASE_URL（須為 https://）。');
        }
        return $publicBase . '/' . ltrim($objectKey, '/');
    }
    return 'media.php?key=' . rawurlencode($objectKey);
}

/**
 * Re-encode raw uploaded bytes (JPEG/PNG/WebP) into a clean JPEG byte string via GD.
 *
 * @return array{jpeg_bytes: string, width: int, height: int}
 */
function social_reencode_to_clean_jpeg(
    string $rawBytes,
    int $maxBytes = 8388608,
    int $maxDimension = 2048,
    int $maxPixels = 40000000
): array {
    if (!extension_loaded('gd')) {
        throw new SocialMediaException('Server missing required PHP extension: gd');
    }
    $len = strlen($rawBytes);
    if ($len === 0) {
        throw new SocialMediaException('上傳的圖片檔案為空。');
    }
    if ($len > $maxBytes) {
        $mb = round($maxBytes / (1024 * 1024), 1);
        throw new SocialMediaException("圖片大小超過上限（最大 {$mb} MB）。");
    }

    $info = @getimagesizefromstring($rawBytes);
    if ($info === false || !isset($info[0], $info[1], $info[2])) {
        throw new SocialMediaException('檔案不是有效的圖片格式（僅支援 JPEG、PNG、WebP）。');
    }

    $srcW = (int) $info[0];
    $srcH = (int) $info[1];
    $imgType = (int) $info[2];

    if ($srcW < 1 || $srcH < 1 || $srcW > 12000 || $srcH > 12000) {
        throw new SocialMediaException('圖片尺寸不合法（過小或超過 12000px 上限）。');
    }
    if ($maxPixels > 0 && ($srcW * $srcH) > $maxPixels) {
        $mp = round($maxPixels / 1_000_000, 1);
        throw new SocialMediaException("圖片總像素超過上限（最大 {$mp}MP）。");
    }

    $allowedTypes = [IMAGETYPE_JPEG, IMAGETYPE_PNG, IMAGETYPE_WEBP];
    if (!in_array($imgType, $allowedTypes, true)) {
        throw new SocialMediaException('不支援的圖片格式，僅允許 JPEG、PNG 或 WebP。');
    }

    $orientation = ($imgType === IMAGETYPE_JPEG) ? social_read_jpeg_orientation($rawBytes) : 1;

    $srcImg = @imagecreatefromstring($rawBytes);
    if ($srcImg === false) {
        throw new SocialMediaException('無法解碼圖片內容，請確認檔案未損毀。');
    }

    if ($orientation !== 1) {
        $srcImg = social_apply_exif_orientation($srcImg, $orientation);
        $srcW = imagesx($srcImg);
        $srcH = imagesy($srcImg);
    }

    $dstW = $srcW;
    $dstH = $srcH;
    if ($maxDimension > 0 && ($srcW > $maxDimension || $srcH > $maxDimension)) {
        $scale = min($maxDimension / $srcW, $maxDimension / $srcH);
        $dstW = max(1, (int) round($srcW * $scale));
        $dstH = max(1, (int) round($srcH * $scale));
    }

    $canvas = imagecreatetruecolor($dstW, $dstH);
    if ($canvas === false) {
        unset($srcImg);
        throw new SocialMediaException('建立影像畫布失敗。');
    }

    $white = imagecolorallocate($canvas, 255, 255, 255);
    imagefilledrectangle($canvas, 0, 0, $dstW, $dstH, $white);
    imagealphablending($canvas, true);

    $copied = imagecopyresampled($canvas, $srcImg, 0, 0, 0, 0, $dstW, $dstH, $srcW, $srcH);
    unset($srcImg);
    if (!$copied) {
        unset($canvas);
        throw new SocialMediaException('圖片重新採樣失敗。');
    }

    ob_start();
    $ok = imagejpeg($canvas, null, 88);
    $jpegBytes = ob_get_clean();
    unset($canvas);

    if (!$ok || !is_string($jpegBytes) || $jpegBytes === '') {
        throw new SocialMediaException('轉存為乾淨 JPEG 格式失敗。');
    }

    return [
        'jpeg_bytes' => $jpegBytes,
        'width' => $dstW,
        'height' => $dstH,
    ];
}

/**
 * Generate an unpredictable object key matching `{prefix}YYYYMMDD-<12hex>.jpg`.
 *
 * @param array<string, mixed> $config
 */
function social_generate_object_key(array $config): string
{
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $ymd = (new DateTimeImmutable('now', $tz))->format('Ymd');
    $prefix = (string) ($config['media']['prefix'] ?? 'social/');
    if ($prefix !== '' && !str_ends_with($prefix, '/')) {
        $prefix .= '/';
    }
    return $prefix . $ymd . '-' . bin2hex(random_bytes(6)) . '.jpg';
}

/**
 * Compute AWS Signature V4 headers for an S3/R2 path-style request.
 *
 * @param array<string, mixed> $mediaCfg
 * @return array{url: string, headers: list<string>}
 */
function social_s3_sign_request(
    array $mediaCfg,
    string $method,
    string $objectKey,
    string $payload,
    string $contentType = '',
    ?int $timestamp = null
): array {
    $endpoint = rtrim((string) $mediaCfg['endpoint'], '/');
    $bucket = trim((string) $mediaCfg['bucket'], '/');
    $region = trim((string) ($mediaCfg['region'] ?? 'auto'));
    $accessKey = (string) $mediaCfg['access_key_id'];
    $secretKey = (string) $mediaCfg['secret_access_key'];

    $parsed = parse_url($endpoint);
    if (!is_array($parsed) || empty($parsed['host']) || empty($parsed['scheme'])) {
        throw new SocialMediaException('Invalid MEDIA_STORAGE_ENDPOINT URL');
    }
    $host = (string) $parsed['host'];
    if (!empty($parsed['port'])) {
        $host .= ':' . $parsed['port'];
    }

    $segments = array_map('rawurlencode', explode('/', ltrim($objectKey, '/')));
    $canonicalUri = '/' . rawurlencode($bucket) . '/' . implode('/', $segments);
    $url = $endpoint . $canonicalUri;

    $ts = $timestamp ?? time();
    $amzDate = gmdate('Ymd\THis\Z', $ts);
    $dateStamp = gmdate('Ymd', $ts);
    $payloadHash = hash('sha256', $payload);

    $headersMap = [
        'host' => $host,
        'x-amz-content-sha256' => $payloadHash,
        'x-amz-date' => $amzDate,
    ];
    if ($contentType !== '') {
        $headersMap['content-type'] = $contentType;
    }
    ksort($headersMap);

    $canonicalHeaders = '';
    $signedHeadersList = [];
    foreach ($headersMap as $hk => $hv) {
        $canonicalHeaders .= $hk . ':' . trim($hv) . "\n";
        $signedHeadersList[] = $hk;
    }
    $signedHeaders = implode(';', $signedHeadersList);

    $canonicalRequest = implode("\n", [
        strtoupper($method),
        $canonicalUri,
        '',
        $canonicalHeaders,
        $signedHeaders,
        $payloadHash,
    ]);

    $scope = "{$dateStamp}/{$region}/s3/aws4_request";
    $stringToSign = implode("\n", [
        'AWS4-HMAC-SHA256',
        $amzDate,
        $scope,
        hash('sha256', $canonicalRequest),
    ]);

    $kDate = hash_hmac('sha256', $dateStamp, 'AWS4' . $secretKey, true);
    $kRegion = hash_hmac('sha256', $region, $kDate, true);
    $kService = hash_hmac('sha256', 's3', $kRegion, true);
    $kSigning = hash_hmac('sha256', 'aws4_request', $kService, true);
    $signature = hash_hmac('sha256', $stringToSign, $kSigning);

    $authHeader = "AWS4-HMAC-SHA256 Credential={$accessKey}/{$scope}, SignedHeaders={$signedHeaders}, Signature={$signature}";

    $outHeaders = [
        "Authorization: {$authHeader}",
        "x-amz-content-sha256: {$payloadHash}",
        "x-amz-date: {$amzDate}",
    ];
    if ($contentType !== '') {
        $outHeaders[] = "Content-Type: {$contentType}";
    }

    return ['url' => $url, 'headers' => $outHeaders];
}

/**
 * Execute an S3/R2 signed HTTP request using cURL.
 *
 * @param array<string, mixed> $mediaCfg
 * @return array{status: int, body: string}
 */
function social_s3_request(array $mediaCfg, string $method, string $objectKey, string $payload = '', string $contentType = ''): array
{
    if (!extension_loaded('curl')) {
        throw new SocialMediaException('Server missing required PHP extension: curl');
    }
    $signed = social_s3_sign_request($mediaCfg, $method, $objectKey, $payload, $contentType);
    $ch = curl_init($signed['url']);
    if ($ch === false) {
        throw new SocialMediaException('Failed to initialize cURL for object storage');
    }

    curl_setopt_array($ch, [
        CURLOPT_CUSTOMREQUEST => strtoupper($method),
        CURLOPT_HTTPHEADER => $signed['headers'],
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT => 30,
        CURLOPT_CONNECTTIMEOUT => 10,
    ]);
    if ($method === 'PUT') {
        curl_setopt($ch, CURLOPT_POSTFIELDS, $payload);
    }

    $respBody = curl_exec($ch);
    $errno = curl_errno($ch);
    $errStr = curl_error($ch);
    $status = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);

    if ($errno !== 0) {
        throw new SocialMediaException("物件儲存連線失敗（cURL #{$errno}）：{$errStr}");
    }

    return ['status' => $status, 'body' => is_string($respBody) ? $respBody : ''];
}

/**
 * Local uploads root directory inside `SOCIAL_STATE_DIR`.
 *
 * @param array<string, mixed> $config
 */
function social_local_media_path(array $config, string $objectKey): string
{
    $prefix = (string) ($config['media']['prefix'] ?? 'social/');
    if (!social_is_valid_object_key($objectKey, $prefix)) {
        throw new SocialMediaException('無效的圖片物件鍵值。');
    }
    $base = rtrim((string) $config['state_dir'], "/\\") . DIRECTORY_SEPARATOR . 'uploads';
    return $base . DIRECTORY_SEPARATOR . str_replace('/', DIRECTORY_SEPARATOR, $objectKey);
}

/**
 * Validate, re-encode to clean `.jpg`, and persist image to S3/R2 or local test storage.
 *
 * @param array<string, mixed> $config
 * @return array{object_key: string, public_url: string, width: int, height: int, size_bytes: int, driver: string}
 */
function social_store_uploaded_image(array $config, string $rawBytes): array
{
    $mediaCfg = $config['media'];
    $reencoded = social_reencode_to_clean_jpeg(
        $rawBytes,
        (int) ($mediaCfg['max_bytes'] ?? 8388608),
        (int) ($mediaCfg['max_dimension'] ?? 2048),
        (int) ($mediaCfg['max_pixels'] ?? 40000000)
    );

    $objectKey = social_generate_object_key($config);
    $driver = (string) ($mediaCfg['driver'] ?? 'local');
    $jpegBytes = $reencoded['jpeg_bytes'];

    if ($driver === 's3') {
        $resp = social_s3_request($mediaCfg, 'PUT', $objectKey, $jpegBytes, 'image/jpeg');
        if ($resp['status'] < 200 || $resp['status'] >= 300) {
            throw new SocialMediaException("圖片上傳物件儲存失敗（HTTP {$resp['status']}）。");
        }
    } else {
        $targetPath = social_local_media_path($config, $objectKey);
        $dir = dirname($targetPath);
        if (!is_dir($dir) && !mkdir($dir, 0750, true) && !is_dir($dir)) {
            throw new SocialMediaException("無法建立本機圖片暫存目錄：{$dir}");
        }
        if (file_put_contents($targetPath, $jpegBytes, LOCK_EX) === false) {
            throw new SocialMediaException('寫入本機圖片檔案失敗。');
        }
    }
    $publicUrl = social_build_image_public_url($config, $objectKey);

    return [
        'object_key' => $objectKey,
        'public_url' => $publicUrl,
        'width' => $reencoded['width'],
        'height' => $reencoded['height'],
        'size_bytes' => strlen($jpegBytes),
        'driver' => $driver,
    ];
}

/**
 * Delete an unreferenced image object from S3/R2 or local test storage.
 *
 * @param array<string, mixed> $config
 */
function social_delete_stored_image(array $config, string $objectKey): bool
{
    $mediaCfg = $config['media'];
    $prefix = (string) ($mediaCfg['prefix'] ?? 'social/');
    if ($objectKey === '' || !social_is_valid_object_key($objectKey, $prefix)) {
        return false;
    }

    $driver = (string) ($mediaCfg['driver'] ?? 'local');
    if ($driver === 's3') {
        $resp = social_s3_request($mediaCfg, 'DELETE', $objectKey);
        return $resp['status'] >= 200 && $resp['status'] < 300;
    }

    $path = social_local_media_path($config, $objectKey);
    if (!is_file($path)) {
        return true;
    }
    return @unlink($path);
}

/**
 * Verify a public image URL is readable by Meta crawlers (`facebookexternalhit/1.1`).
 *
 * @return array{ok: bool, status: int, content_type: string, error: string}
 */
function social_verify_image_url_readable(string $url): array
{
    if (!extension_loaded('curl')) {
        return ['ok' => false, 'status' => 0, 'content_type' => '', 'error' => 'cURL extension missing'];
    }
    if (!preg_match('#^https://#i', $url)) {
        return ['ok' => false, 'status' => 0, 'content_type' => '', 'error' => 'Public image URL must use https://'];
    }
    $ch = curl_init($url);
    if ($ch === false) {
        return ['ok' => false, 'status' => 0, 'content_type' => '', 'error' => 'Failed to initialize cURL'];
    }
    curl_setopt_array($ch, [
        CURLOPT_NOBODY => true,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_FOLLOWLOCATION => true,
        CURLOPT_MAXREDIRS => 3,
        CURLOPT_TIMEOUT => 15,
        CURLOPT_USERAGENT => 'facebookexternalhit/1.1',
    ]);
    curl_exec($ch);
    $errno = curl_errno($ch);
    $err = curl_error($ch);
    $status = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $ct = (string) curl_getinfo($ch, CURLINFO_CONTENT_TYPE);
    curl_close($ch);

    if ($errno !== 0) {
        return ['ok' => false, 'status' => 0, 'content_type' => '', 'error' => $err];
    }
    $ok = ($status === 200) && str_contains(strtolower($ct), 'image/jpeg');
    return ['ok' => $ok, 'status' => $status, 'content_type' => $ct, 'error' => $ok ? '' : "Unexpected HTTP {$status} / {$ct}"];
}
