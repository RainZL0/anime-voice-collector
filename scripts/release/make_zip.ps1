# Builds the Windows download: the repo as committed, uv.exe, release-manifest.json, and start.bat
# and terminal.bat at the top. It holds no Python and no libraries; start.bat installs them on the
# first start, from uv.lock. The release workflow (.github/workflows/release.yml) runs this on each
# version tag.
#
#   pwsh scripts/release/make_zip.ps1                     # from HEAD, with the uv on PATH
#   pwsh scripts/release/make_zip.ps1 -Ref (git write-tree)   # from what is staged, to try it
#
# The result is dist/anime-voice-collector-v<version>-windows.zip and dist/latest.json.

param(
    # Commit or tree to package. Files not in it, even if present here, are left out.
    [string]$Ref = 'HEAD',
    # Must equal the version in pyproject.toml; the workflow passes the tag without its "v".
    [string]$Version,
    # Mark this build as a pre-release in latest.json.
    [switch]$Prerelease,
    # GitHub repository slug used to build download URLs in latest.json.
    [string]$Repo = 'RainZL0/anime-voice-collector',
    # uv.exe to ship; if omitted, the uv on PATH.
    [string]$Uv = (Get-Command uv -ErrorAction Stop).Source,
    [string]$Out = 'dist'
)

$ErrorActionPreference = 'Stop'
$repoRoot = (git rev-parse --show-toplevel).Trim()
Set-Location $repoRoot

$projectVersion = (git show "${Ref}:pyproject.toml" | Select-String -Pattern '^version = "(.+)"$').Matches[0].Groups[1].Value
if (-not $Version) { $Version = $projectVersion }
if ($Version -ne $projectVersion) {
    throw "Version $Version does not match pyproject.toml ($projectVersion)."
}

$isPrerelease = $Prerelease.IsPresent -or ($Version -match '(-(alpha|beta|rc|pre|dev)|(a|b|rc|dev)\d+$)')

$name = "anime-voice-collector-v$Version-windows"
$stage = Join-Path $Out $name
$folder = Join-Path $stage 'anime-voice-collector'
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force $folder | Out-Null

# git archive writes the files with the line endings .gitattributes gives them, so the .bat files
# get the CRLF that cmd.exe needs.
$tar = Join-Path $stage 'source.tar'
git archive --format=tar -o $tar $Ref
if ($LASTEXITCODE -ne 0) { throw "git archive $Ref failed." }
tar -xf $tar -C $folder
if ($LASTEXITCODE -ne 0) { throw 'Unpacking the archive failed.' }
Remove-Item $tar

Copy-Item (Join-Path $folder 'scripts/release/start.bat') $folder
Copy-Item (Join-Path $folder 'scripts/release/terminal.bat') $folder
Copy-Item $Uv (Join-Path $folder 'uv.exe')
$uvVersion = (& $Uv --version).Trim()

# Write release-manifest.json so the in-app updater knows every file owned by this release and can
# clean up files removed in later versions without touching workspace/, .venv/, or .runtime/.
$folderAbs = (Resolve-Path $folder).Path
$prefix = $folderAbs.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
$fileHashes = [ordered]@{}
Get-ChildItem -Path $folderAbs -Recurse -File | Sort-Object FullName | ForEach-Object {
    $rel = $_.FullName.Substring($prefix.Length).Replace('\', '/')
    $fileHashes[$rel] = (Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()
}
$manifest = [ordered]@{
    schema     = 1
    version    = $Version
    uv_version = $uvVersion
    files      = $fileHashes
}
$manifestJson = $manifest | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText((Join-Path $folder 'release-manifest.json'), $manifestJson, [System.Text.UTF8Encoding]::new($false))

$zip = Join-Path $Out "$name.zip"
if (Test-Path $zip) { Remove-Item $zip }
Compress-Archive -Path $folder -DestinationPath $zip -CompressionLevel Optimal
Remove-Item -Recurse -Force $stage

$zipItem = Get-Item $zip
$sizeBytes = $zipItem.Length
$sizeMb = $sizeBytes / 1MB
$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()

$tag = "v$Version"
$latestMeta = [ordered]@{
    schema       = 1
    version      = $Version
    tag          = $tag
    prerelease   = $isPrerelease
    published_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    zip_name     = "$name.zip"
    zip_url      = "https://github.com/$Repo/releases/download/$tag/$name.zip"
    zip_sha256   = $hash
    zip_size     = $sizeBytes
    release_url  = "https://github.com/$Repo/releases/tag/$tag"
    notes_zh     = ''
    notes_en     = ''
}
$latestPath = Join-Path $Out 'latest.json'
[System.IO.File]::WriteAllText($latestPath, ($latestMeta | ConvertTo-Json -Depth 4), [System.Text.UTF8Encoding]::new($false))

Write-Output ("{0}  {1:N1} MB  ({2})" -f $zip, $sizeMb, $uvVersion)
Write-Output "SHA-256 $hash"
Write-Output "Metadata $latestPath"
