# Sales watch: laptop fallback. Run once in PowerShell; it needs no token:
#   powershell -ExecutionPolicy Bypass -File setup-laptop-scan.ps1 -Topic <laptop feed name>
# The feed name is private and is not stored in this repo.
param([Parameter(Mandatory = $true)][string]$Topic)
if ($Topic -notmatch '^[A-Za-z0-9_-]{12,64}$') { throw 'Topic must be 12-64 letters, digits, - or _' }
# Installs an hourly task (5:20 AM - 11:20 PM while the laptop is awake) that copies
# each store's catalog, trims it to the fields watch.py uses, and posts it to a private
# ntfy topic. The GitHub checker uses that copy only for stores that block GitHub.
& {
$dir = "$env:LOCALAPPDATA\SalesWatch"
New-Item -ItemType Directory -Force $dir | Out-Null
(@'
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::Expect100Continue = $false
Add-Type -AssemblyName System.Web.Extensions
$dir = Join-Path $env:LOCALAPPDATA 'SalesWatch'
$log = Join-Path $dir 'last-run.txt'
$topic = '__TOPIC__'
$ua = 'Mozilla/5.0 (compatible; personal-sales-watch/2.0; home laptop, hourly)'
try {
  if ((Get-Date).Hour -lt 5) { exit 0 }
  $js = [System.Web.Script.Serialization.JavaScriptSerializer]::new()
  $js.MaxJsonLength = [int]::MaxValue
  $stores = 'duckhead.com','shop.rhoback.com','greysonclothiers.com','holdernessandbourne.com','www.bluegrassfairway.com'
  $work = Join-Path $dir 'pages'
  Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
  New-Item -ItemType Directory $work | Out-Null
  $done = @(); $failed = @()
  foreach ($s in $stores) {
    try {
      # Plain .NET lists and dictionaries only: PowerShell-wrapped objects break Serialize().
      $all = [System.Collections.ArrayList]::new()
      for ($p = 1; $p -le 40; $p++) {
        $r = Invoke-WebRequest -UseBasicParsing -UserAgent $ua -TimeoutSec 30 -Uri "https://$s/products.json?limit=250&page=$p"
        $batch = $js.DeserializeObject($r.Content)['products']
        if (-not $batch -or $batch.Count -eq 0) { break }
        foreach ($x in $batch) {
          $vs = [System.Collections.ArrayList]::new()
          foreach ($v in $x['variants']) {
            $d = [System.Collections.Generic.Dictionary[string,object]]::new()
            foreach ($k in 'price','compare_at_price','available','option1','option2','option3') { $d[$k] = $v[$k] }
            [void]$vs.Add($d)
          }
          $os = [System.Collections.ArrayList]::new()
          foreach ($o in $x['options']) {
            $d = [System.Collections.Generic.Dictionary[string,object]]::new()
            $d['name'] = $o['name']
            [void]$os.Add($d)
          }
          $prod = [System.Collections.Generic.Dictionary[string,object]]::new()
          foreach ($k in 'id','title','handle','product_type','tags') { $prod[$k] = $x[$k] }
          $prod['options'] = $os
          $prod['variants'] = $vs
          [void]$all.Add($prod)
        }
        Start-Sleep -Milliseconds 600
      }
      if ($all.Count -eq 0) { throw 'empty catalog' }
      $root = [System.Collections.Generic.Dictionary[string,object]]::new()
      $root['products'] = $all
      [IO.File]::WriteAllText((Join-Path $work "$($s)_1.json"), $js.Serialize($root))
      $done += $s
    } catch { $failed += "$s ($($_.Exception.Message))" }
    Start-Sleep -Seconds 2
  }
  if ($done.Count -eq 0) { throw "no store answered: $($failed -join '; ')" }
  $zip = Join-Path $dir 'catalogs.zip'
  Remove-Item $zip -ErrorAction SilentlyContinue
  Compress-Archive -Path (Join-Path $work '*') -DestinationPath $zip
  $kb = [math]::Round((Get-Item $zip).Length / 1KB)
  $sent = $false
  for ($i = 1; $i -le 3 -and -not $sent; $i++) {
    try {
      Invoke-RestMethod -Method Put -Uri "https://ntfy.sh/$topic" -InFile $zip -UserAgent $ua -TimeoutSec 120 -Headers @{ Filename = 'catalogs.zip' } | Out-Null
      $sent = $true
    } catch { $last = $_.Exception.Message; Start-Sleep -Seconds (10 * $i) }
  }
  if (-not $sent) { throw "upload failed after 3 tries ($kb KB): $last" }
  $msg = "$(Get-Date -Format s) ok, $($done.Count) stores, $kb KB"
  if ($failed) { $msg += ", skipped: $($failed -join '; ')" }
  $msg | Set-Content $log
} catch {
  "$(Get-Date -Format s) FAILED: $($_.Exception.Message)" | Set-Content $log
  exit 1
}
'@).Replace('__TOPIC__', $Topic) | Set-Content "$dir\laptop-scan.ps1" -Encoding UTF8
Unregister-ScheduledTask -TaskName 'Sales watch (home)' -Confirm:$false -ErrorAction SilentlyContinue
$t = New-ScheduledTaskTrigger -Daily -At 5:20am
$t.Repetition = (New-ScheduledTaskTrigger -Once -At 5:20am -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Hours 18 -Minutes 5)).Repetition
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$dir\laptop-scan.ps1`""
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName 'Sales watch (laptop)' -Action $a -Trigger $t -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName 'Sales watch (laptop)'
'Done. The first laptop scan is running now. Tell Claude.'
}
