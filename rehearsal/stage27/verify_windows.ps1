param([Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ManifestSha,[switch]$Offline)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Security
[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12
$base='https://github.com/antonina-katlinskaya/kufar-radar/releases/download/bir-recovery-stage27-2026-12-12/'
$root=Join-Path $env:LOCALAPPDATA 'KufarRadarRecovery'
$cache=Join-Path $root 'checkpoint-2026-12-12'
[IO.Directory]::CreateDirectory($cache)|Out-Null
function Get-Sha([byte[]]$bytes){
 $h=[Security.Cryptography.SHA256]::Create()
 try{return ([BitConverter]::ToString($h.ComputeHash($bytes))).Replace('-','').ToLowerInvariant()}finally{$h.Dispose()}
}
function Copy-Bytes([byte[]]$data,[int]$offset,[int]$length){
 if($offset -lt 0 -or $length -lt 0 -or $offset+$length -gt $data.Length){throw 'Invalid byte range'}
 $dest=New-Object byte[] $length
 [Buffer]::BlockCopy($data,$offset,$dest,0,$length)
 return ,$dest
}
function Ensure-Asset([string]$name,[string]$sha,[long]$size=-1){
 if($name -notmatch '^[A-Za-z0-9._-]+$' -or $name -in @('.','..')){throw 'Invalid asset name'}
 $path=Join-Path $cache $name
 if(-not (Test-Path -LiteralPath $path)){
  if($Offline){throw "Missing offline file: $name"}
  $tmp=$path+'.partial'
  try{
   Invoke-WebRequest -UseBasicParsing -Uri ($base+$name) -OutFile $tmp -TimeoutSec 300
   $h=(Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLowerInvariant()
   if($h -ne $sha -or ($size -ge 0 -and (Get-Item -LiteralPath $tmp).Length -ne $size)){throw 'Downloaded file mismatch'}
   [IO.File]::Move($tmp,$path)
  }finally{if(Test-Path -LiteralPath $tmp){Remove-Item -LiteralPath $tmp -Force}}
 }
 if((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -ne $sha){throw 'Existing ciphertext digest mismatch'}
 if($size -ge 0 -and (Get-Item -LiteralPath $path).Length -ne $size){throw 'Existing ciphertext size mismatch'}
 return $path
}
$mPath=Ensure-Asset 'manifest.json' $ManifestSha
$m=Get-Content -LiteralPath $mPath -Raw -Encoding UTF8|ConvertFrom-Json
if($m.version -ne 2 -or $m.files.Count -ne 31){throw 'Wrong recovery manifest'}
$keyPath=Join-Path $root 'stage27-rsa3072.dpapi'
$xml=[Text.Encoding]::UTF8.GetString([Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($keyPath),$null,[Security.Cryptography.DataProtectionScope]::CurrentUser))
$rsa=[Security.Cryptography.RSACng]::new(3072)
$rsa.FromXmlString($xml);$xml=$null
$verified=0;[long]$compressed=0
try{
 foreach($item in $m.files){
  $file=Ensure-Asset $item.name $item.sha256 $item.bytes
  $blob=[IO.File]::ReadAllBytes($file)
  if([Text.Encoding]::ASCII.GetString($blob,0,4) -ne 'KRB2'){throw 'Invalid backup magic'}
  $headerSize=[int]($blob[4]*16777216L+$blob[5]*65536L+$blob[6]*256L+$blob[7])
  if($headerSize -le 0 -or $headerSize -gt 65536){throw 'Invalid header length'}
  $header=Copy-Bytes $blob 8 $headerSize
  $meta=[Text.Encoding]::ASCII.GetString($header)|ConvertFrom-Json
  if($meta.v -ne 2 -or $meta.algorithm -ne 'RSA-OAEP-SHA256+Fernet'){throw 'Invalid backup algorithm'}
  $key=$null
  foreach($recipient in $meta.recipients){
   try{$key=$rsa.Decrypt([Convert]::FromBase64String($recipient.wrapped),[Security.Cryptography.RSAEncryptionPadding]::OaepSHA256);break}catch{}
  }
  if($null -eq $key -or $key.Length -ne 32){throw 'No matching recovery key'}
  $token=Copy-Bytes $blob (8+$headerSize) ($blob.Length-8-$headerSize)
  if($token.Length -lt 73 -or $token[0] -ne 128){throw 'Invalid Fernet token'}
  $sign=Copy-Bytes $key 0 16
  $enc=Copy-Bytes $key 16 16
  $hmac=[Security.Cryptography.HMACSHA256]::new($sign)
  try{$tag=$hmac.ComputeHash($token,0,$token.Length-32)}finally{$hmac.Dispose()}
  $diff=0
  for($i=0;$i -lt 32;$i++){$diff=$diff -bor ($tag[$i] -bxor $token[$token.Length-32+$i])}
  if($diff -ne 0){throw 'Fernet authentication failed'}
  $aes=[Security.Cryptography.Aes]::Create()
  try{
   $aes.Mode=[Security.Cryptography.CipherMode]::CBC;$aes.Padding=[Security.Cryptography.PaddingMode]::PKCS7
   $aes.Key=$enc;$aes.IV=Copy-Bytes $token 9 16
   $dec=$aes.CreateDecryptor()
   try{$plain=$dec.TransformFinalBlock($token,25,$token.Length-57)}finally{$dec.Dispose()}
  }finally{$aes.Dispose()}
  $headerDigest=Copy-Bytes $plain 0 32
  if(([BitConverter]::ToString($headerDigest)).Replace('-','').ToLowerInvariant() -ne (Get-Sha $header)){throw 'Header authentication failed'}
  $payload=Copy-Bytes $plain 32 ($plain.Length-32)
  if($payload.Length -ne $meta.compressed_bytes -or (Get-Sha $payload) -ne $meta.compressed_sha256){throw 'Recovered payload digest mismatch'}
  if($meta.compressed_sha256 -ne $item.metadata.compressed_sha256){throw 'Manifest payload mismatch'}
  $compressed+=$payload.Length;$verified++
  [Array]::Clear($key,0,$key.Length);[Array]::Clear($plain,0,$plain.Length);[Array]::Clear($payload,0,$payload.Length)
  $blob=$null;$token=$null;$plain=$null;$payload=$null
  if($verified % 5 -eq 0){Write-Output "STAGE27_DEVICE_PROGRESS $verified"}
 }
}finally{$rsa.Dispose()}
if($verified -ne $m.files.Count){throw 'Incomplete verification'}
$result=[ordered]@{device=$env:COMPUTERNAME;ciphertext_files_verified=$verified;compressed_bytes_recovered=$compressed;cloudflare_api_used=$false;offline=[bool]$Offline;manifest_sha256=$ManifestSha;local_ciphertext_cache=$cache}
$result|ConvertTo-Json -Compress|Set-Content -LiteralPath (Join-Path $cache 'verification-crypto.json') -Encoding UTF8
Write-Output ('STAGE27_DEVICE_CRYPTO '+($result|ConvertTo-Json -Compress))
