﻿# TG Dispatcher — лаунчер (git-деплой).
# Разворачивает панель на сервере из GitHub-репозитория и открывает её
# в современном окне. Тебе на ПК нужны только launcher.ps1 и start.bat —
# весь код панели приходит на сервер из репозитория (git clone/pull).

$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Windows.Forms
  Add-Type -AssemblyName System.Drawing
  [System.Windows.Forms.Application]::EnableVisualStyles()
} catch {
  [System.Windows.Forms.MessageBox]::Show("Не удалось загрузить формы Windows: $($_.Exception.Message)")
  return
}

$script:root    = $PSScriptRoot
if (-not $script:root) { $script:root = Split-Path -Parent $MyInvocation.MyCommand.Path }
$script:cfgPath = Join-Path $script:root 'panel.cfg'
$script:sshDir  = Join-Path $env:USERPROFILE '.ssh'
$script:keyPath = Join-Path $script:sshDir 'id_ed25519'
$script:askpass = Join-Path $script:root 'askpass.exe'
$script:sshOpts = @('-o','StrictHostKeyChecking=accept-new','-o','ConnectTimeout=20')
$script:DEFAULT_REPO = 'https://github.com/rulka8989-lgtm/panel'

$script:tunnel = $null
$script:proc = $null
$script:steps = @()
$script:stepIx = 0
$script:onDone = $null
$script:outFile = $null
$script:errFile = $null
$script:outPos = 0
$script:errPos = 0
$script:pwFile = $null
$script:cfg = $null

function Load-Cfg {
  $h = @{ SRV_PORT='22'; REMOTE_DIR='/opt/tg_panel'; APP_PORT='8000'; SRV_USER='root';
          REPO_URL=$script:DEFAULT_REPO; GH_TOKEN='' }
  if (Test-Path $script:cfgPath) {
    foreach ($line in Get-Content $script:cfgPath) {
      if ($line -match '^\s*([^=]+)=(.*)$') { $h[$matches[1].Trim()] = $matches[2].Trim() }
    }
  }
  if (-not $h.REPO_URL) { $h.REPO_URL = $script:DEFAULT_REPO }
  return $h
}
function Save-Cfg($h) {
  @("SRV_HOST=$($h.SRV_HOST)","SRV_USER=$($h.SRV_USER)","SRV_PORT=$($h.SRV_PORT)",
    "REMOTE_DIR=$($h.REMOTE_DIR)","APP_PORT=$($h.APP_PORT)",
    "REPO_URL=$($h.REPO_URL)","GH_TOKEN=$($h.GH_TOKEN)") -join "`r`n" |
    Set-Content -Path $script:cfgPath -Encoding ASCII
}

function Append($t){ $script:txtLog.AppendText($t); $script:txtLog.SelectionStart=$script:txtLog.TextLength; $script:txtLog.ScrollToCaret() }
function Log($m){ Append(("[{0}] {1}`r`n" -f (Get-Date -Format 'HH:mm:ss'), $m)) }
function Status($m){ $script:lblStatus.Text=$m }

function Repo-CloneUrl {
  $u = $script:cfg.REPO_URL
  if ($script:cfg.GH_TOKEN) {
    $u = $u -replace '^https://', ("https://" + $script:cfg.GH_TOKEN + "@")
  }
  return $u
}

function Show-Panel {
  $base = "http://127.0.0.1:" + $script:cfg.APP_PORT
  $edge = @((Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe')) |
          Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
  $chrome = @((Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
              (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe')) |
            Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
  if     ($edge)   { Start-Process $edge   -ArgumentList "--app=$base", "--window-size=1280,860" }
  elseif ($chrome) { Start-Process $chrome -ArgumentList "--app=$base", "--window-size=1280,860" }
  else             { Start-Process $base }
  Status ("Панель открыта в отдельном окне — " + $base)
}

function Ensure-Key {
  if (-not (Test-Path $script:sshDir)) { New-Item -ItemType Directory -Path $script:sshDir | Out-Null }
  if (-not (Test-Path $script:keyPath)) {
    Log 'Создаю SSH-ключ...'
    $env:KP = $script:keyPath
    & cmd /c 'ssh-keygen -t ed25519 -N "" -f "%KP%" -q' | Out-Null
    Remove-Item Env:\KP -ErrorAction SilentlyContinue
  }
}
function Build-AskPass {
  if (Test-Path $script:askpass) { return $true }
  $src = @'
using System;
using System.IO;
class AskPass { static void Main(){ string f=Environment.GetEnvironmentVariable("SSH_PW_FILE"); if(f!=null && File.Exists(f)) Console.Write(File.ReadAllText(f)); } }
'@
  try { Add-Type -TypeDefinition $src -OutputType ConsoleApplication -OutputAssembly $script:askpass -ErrorAction Stop; return (Test-Path $script:askpass) }
  catch { return $false }
}
function Set-PwEnv { $env:SSH_ASKPASS=$script:askpass; $env:SSH_ASKPASS_REQUIRE='force'; $env:SSH_PW_FILE=$script:pwFile; $env:DISPLAY='localhost:0' }
function Clear-PwEnv {
  Remove-Item Env:\SSH_ASKPASS,Env:\SSH_ASKPASS_REQUIRE,Env:\SSH_PW_FILE,Env:\DISPLAY -ErrorAction SilentlyContinue
  if ($script:pwFile -and (Test-Path $script:pwFile)) { Remove-Item $script:pwFile -Force -ErrorAction SilentlyContinue }
}
function Read-New([ref]$pos,$file){
  if (-not (Test-Path $file)) { return '' }
  try { $fs=[System.IO.File]::Open($file,'Open','Read','ReadWrite'); $sr=New-Object System.IO.StreamReader($fs); $all=$sr.ReadToEnd(); $sr.Close(); $fs.Close() } catch { return '' }
  if ($all.Length -gt $pos.Value) { $n=$all.Substring($pos.Value); $pos.Value=$all.Length; return $n }
  return ''
}
function Quote($s){ '"' + ($s -replace '"','\"') + '"' }

function Start-NextStep {
  if ($script:stepIx -ge $script:steps.Count) {
    $script:timer.Stop(); $script:pb.Visible=$false
    if ($script:onDone) { & $script:onDone }
    Set-Buttons $true; return
  }
  $step = $script:steps[$script:stepIx]
  Status ("Шаг {0} из {1} — {2}" -f ($script:stepIx+1), $script:steps.Count, $step.Name)
  Log ("→ " + $step.Name)
  if ($step.SetEnv) { Set-PwEnv }
  $script:outFile=[System.IO.Path]::GetTempFileName(); $script:errFile=[System.IO.Path]::GetTempFileName()
  $script:outPos=0; $script:errPos=0
  $sshStr=($script:sshOpts -join ' '); $port=$script:cfg.SRV_PORT; $uh="$($script:cfg.SRV_USER)@$($script:cfg.SRV_HOST)"
  $cmdLine = "ssh $sshStr -p $port $uh " + (Quote $step.Remote) + " < nul > " + (Quote $script:outFile) + " 2> " + (Quote $script:errFile)
  try { $script:proc = Start-Process -FilePath $env:ComSpec -ArgumentList "/c $cmdLine" -WindowStyle Hidden -PassThru }
  catch { Log ("[!] Не удалось запустить: " + $_.Exception.Message); Fail-Run; return }
}
function Pump {
  if ($null -eq $script:proc) { return }
  $t=Read-New ([ref]$script:outPos) $script:outFile; if ($t){Append $t}
  $e=Read-New ([ref]$script:errPos) $script:errFile; if ($e){Append $e}
  if ($script:proc.HasExited) {
    $t=Read-New ([ref]$script:outPos) $script:outFile; if ($t){Append $t}
    $e=Read-New ([ref]$script:errPos) $script:errFile; if ($e){Append $e}
    $code=$script:proc.ExitCode; $step=$script:steps[$script:stepIx]
    if ($step.SetEnv) { Clear-PwEnv }
    $script:proc=$null
    Remove-Item $script:outFile,$script:errFile -Force -ErrorAction SilentlyContinue
    if ($code -ne 0 -and $step.Fatal) {
      Log ("[!] Шаг не прошёл: {0} (код {1})" -f $step.Name, $code)
      if ($step.Name -like '*ключ*') { [System.Windows.Forms.MessageBox]::Show("Сервер не принял пароль. Проверь IP и пароль.","Ошибка входа") }
      if ($step.Name -like '*git*' -or $step.Name -like '*код*') { [System.Windows.Forms.MessageBox]::Show("Не удалось получить код из репозитория. Если репозиторий приватный — сделай его Public или добавь токен в настройке.","Git") }
      Fail-Run; return
    }
    if ($code -ne 0) { Log ("(код {0}, продолжаю)" -f $code) }
    $script:stepIx++; Start-NextStep
  }
}
function Fail-Run { $script:timer.Stop(); $script:pb.Visible=$false; Clear-PwEnv; Status 'Ошибка — смотри лог'; Set-Buttons $true }
function Run-Steps($steps,$onDone){ $script:steps=$steps; $script:onDone=$onDone; $script:stepIx=0; Set-Buttons $false; $script:pb.Visible=$true; $script:timer.Start(); Start-NextStep }

function Ssh-Step($name,$remote,$fatal,$setEnv){ return @{ Name=$name; Remote=$remote; Fatal=$fatal; SetEnv=$setEnv } }

function Git-DeployCmd {
  $dir=$script:cfg.REMOTE_DIR; $url=Repo-CloneUrl
  # data/ (база аккаунтов) НИКОГДА не трогаем: при первом переходе на git
  # клонируем во временную папку и переносим туда существующий data/.
  # data/ (база аккаунтов) НИКОГДА не трогаем.
  return "command -v git >/dev/null 2>&1 || { apt-get update -y >/dev/null 2>&1; DEBIAN_FRONTEND=noninteractive apt-get install -y git >/dev/null 2>&1; }; if [ -d $dir/.git ]; then echo pull; git -C $dir fetch -q --depth 1 origin main && git -C $dir reset --hard -q origin/main; else echo first-git; tmp=`$(mktemp -d); git clone --depth 1 $url `$tmp/repo && { if [ -d $dir/data ]; then cp -r $dir/data `$tmp/repo/data; fi; rm -rf $dir; mv `$tmp/repo $dir; }; fi"
}

function Start-Tunnel {
  Stop-Tunnel
  $a=$script:sshOpts + @('-p',$script:cfg.SRV_PORT,'-N','-L',"$($script:cfg.APP_PORT):127.0.0.1:$($script:cfg.APP_PORT)","$($script:cfg.SRV_USER)@$($script:cfg.SRV_HOST)")
  $script:tunnel=Start-Process ssh -ArgumentList $a -WindowStyle Hidden -PassThru
}
function Stop-Tunnel { if ($script:tunnel -and -not $script:tunnel.HasExited){ try{$script:tunnel.Kill()}catch{} }; $script:tunnel=$null }

function Do-Install {
  $ip=$script:txtHost.Text.Trim(); $user=$script:txtUser.Text.Trim(); if(-not $user){$user='root'}
  $pw=$script:txtPass.Text
  if(-not $ip){[System.Windows.Forms.MessageBox]::Show('Укажи IP сервера');return}
  if(-not $pw){[System.Windows.Forms.MessageBox]::Show('Укажи пароль от сервера');return}
  $script:cfg=Load-Cfg; $script:cfg.SRV_HOST=$ip; $script:cfg.SRV_USER=$user
  if ($script:txtRepo.Text.Trim()){ $script:cfg.REPO_URL=$script:txtRepo.Text.Trim() }
  if ($script:txtToken.Text.Trim()){ $script:cfg.GH_TOKEN=$script:txtToken.Text.Trim() }
  Ensure-Key
  if(-not (Build-AskPass)){[System.Windows.Forms.MessageBox]::Show('Нужен .NET Framework (есть на Win10/11).');return}
  $script:pwFile=[System.IO.Path]::GetTempFileName(); [System.IO.File]::WriteAllText($script:pwFile,$pw)
  $pub=(Get-Content "$($script:keyPath).pub" -Raw).Trim()
  $keyCmd="mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo '$pub' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && sort -u -o ~/.ssh/authorized_keys ~/.ssh/authorized_keys"
  $dir=$script:cfg.REMOTE_DIR; $port=$script:cfg.APP_PORT
  $steps=@(
    (Ssh-Step 'Устанавливаю ключ (нужен пароль)' $keyCmd $true $true),
    (Ssh-Step 'Получаю код из git' (Git-DeployCmd) $true $false),
    (Ssh-Step 'Ставлю зависимости (главная пауза)' "cd $dir && sh server_setup.sh" $true $false),
    (Ssh-Step 'Запускаю панель' "cd $dir && sh server_run.sh $port" $true $false)
  )
  $done={ Save-Cfg $script:cfg; Switch-Mode $true; Start-Tunnel; Start-Sleep -Seconds 3; Log 'Готово!'; Show-Panel }
  Log ("Устанавливаю на {0}@{1} из {2}" -f $user,$ip,$script:cfg.REPO_URL)
  Run-Steps $steps $done
}
function Do-Start {
  $script:cfg=Load-Cfg; if(-not $script:cfg.SRV_HOST){return}
  $dir=$script:cfg.REMOTE_DIR; $port=$script:cfg.APP_PORT
  $steps=@(
    (Ssh-Step 'Обновляю код из git' (Git-DeployCmd) $true $false),
    (Ssh-Step 'Перезапускаю панель' "cd $dir && sh server_stop.sh; sh server_run.sh $port" $true $false)
  )
  Run-Steps $steps { Start-Tunnel; Start-Sleep -Seconds 3; Show-Panel }
}
function Do-Update {
  $script:cfg=Load-Cfg; if(-not $script:cfg.SRV_HOST){return}
  $dir=$script:cfg.REMOTE_DIR; $port=$script:cfg.APP_PORT
  $steps=@(
    (Ssh-Step 'Обновляю код из git' (Git-DeployCmd) $true $false),
    (Ssh-Step 'Переустанавливаю зависимости и перезапускаю' "cd $dir && sh server_setup.sh && sh server_stop.sh; sh server_run.sh $port" $true $false)
  )
  Run-Steps $steps { Start-Tunnel; Start-Sleep -Seconds 3; Log 'Обновлено из git.'; Show-Panel }
}
function Do-Stop {
  $script:cfg=Load-Cfg; Stop-Tunnel
  if ($script:cfg.SRV_HOST){ Run-Steps @((Ssh-Step 'Останавливаю панель' "cd $($script:cfg.REMOTE_DIR) && sh server_stop.sh" $false $false)) { Status 'Остановлена'; Log 'Остановлена.' } }
}

function Set-Buttons($en){ foreach($b in @($script:btnInstall,$script:btnStart,$script:btnStop,$script:btnUpdate,$script:btnOpen)){ if($b){$b.Enabled=$en} } }
function Switch-Mode($cfgd){
  $script:grpSetup.Visible=-not $cfgd; $script:btnInstall.Visible=-not $cfgd
  $script:btnStart.Visible=$cfgd; $script:btnStop.Visible=$cfgd; $script:btnUpdate.Visible=$cfgd; $script:btnOpen.Visible=$cfgd
  if ($cfgd){ $script:lblStatus.Location=New-Object System.Drawing.Point(20,96); $script:txtLog.Location=New-Object System.Drawing.Point(20,124); $script:txtLog.Size=New-Object System.Drawing.Size(945,470) }
  else { $script:lblStatus.Location=New-Object System.Drawing.Point(20,330); $script:txtLog.Location=New-Object System.Drawing.Point(20,356); $script:txtLog.Size=New-Object System.Drawing.Size(945,240) }
}

try {
  $form=New-Object System.Windows.Forms.Form
  $form.Text='TG Dispatcher'; $form.Size=New-Object System.Drawing.Size(1000,660)
  $form.StartPosition='CenterScreen'; $form.MinimumSize=New-Object System.Drawing.Size(840,560)
  $form.BackColor=[System.Drawing.Color]::FromArgb(23,28,36); $form.Font=New-Object System.Drawing.Font('Segoe UI',10); $form.ForeColor=[System.Drawing.Color]::White

  $title=New-Object System.Windows.Forms.Label
  $title.Text='Панель диспетчера Telegram'; $title.Font=New-Object System.Drawing.Font('Segoe UI',13,[System.Drawing.FontStyle]::Bold)
  $title.Location=New-Object System.Drawing.Point(20,12); $title.Size=New-Object System.Drawing.Size(600,30); $form.Controls.Add($title)

  $grpSetup=New-Object System.Windows.Forms.GroupBox
  $grpSetup.Text='Первая настройка'; $grpSetup.ForeColor=[System.Drawing.Color]::Gainsboro
  $grpSetup.Location=New-Object System.Drawing.Point(20,96); $grpSetup.Size=New-Object System.Drawing.Size(945,225); $form.Controls.Add($grpSetup); $script:grpSetup=$grpSetup

  function Add-Field($parent,$label,$y,$default,[switch]$Pass){
    $l=New-Object System.Windows.Forms.Label; $l.Text=$label; $l.ForeColor=[System.Drawing.Color]::Gainsboro
    $l.Location=New-Object System.Drawing.Point(15,$y); $l.Size=New-Object System.Drawing.Size(150,24); $parent.Controls.Add($l)
    $t=New-Object System.Windows.Forms.TextBox; $t.Location=New-Object System.Drawing.Point(170,($y-3)); $t.Size=New-Object System.Drawing.Size(740,26); $t.Text=$default
    if($Pass){$t.UseSystemPasswordChar=$true}; $parent.Controls.Add($t); return $t
  }
  $cfg0=Load-Cfg
  $script:txtHost=Add-Field $grpSetup 'IP сервера:' 30 ''
  $script:txtUser=Add-Field $grpSetup 'Пользователь:' 64 'root'
  $script:txtPass=Add-Field $grpSetup 'Пароль сервера:' 98 '' -Pass
  $chkShow=New-Object System.Windows.Forms.CheckBox; $chkShow.Text='Показать пароль'; $chkShow.ForeColor=[System.Drawing.Color]::Gainsboro
  $chkShow.Location=New-Object System.Drawing.Point(170,128); $chkShow.Size=New-Object System.Drawing.Size(200,22)
  $chkShow.Add_CheckedChanged({ $script:txtPass.UseSystemPasswordChar = -not $chkShow.Checked }); $grpSetup.Controls.Add($chkShow)
  $script:txtRepo=Add-Field $grpSetup 'GitHub репо:' 156 $cfg0.REPO_URL
  $script:txtToken=Add-Field $grpSetup 'Токен (если приват):' 190 ''

  $btnInstall=New-Object System.Windows.Forms.Button; $btnInstall.Text='Установить и запустить'
  $btnInstall.Location=New-Object System.Drawing.Point(20,330); $btnInstall.Size=New-Object System.Drawing.Size(945,36)
  $btnInstall.BackColor=[System.Drawing.Color]::FromArgb(99,102,241); $btnInstall.FlatStyle='Flat'; $btnInstall.Add_Click({Do-Install}); $form.Controls.Add($btnInstall); $script:btnInstall=$btnInstall

  function Make-Btn($text,$x,$w,$color,$action){
    $b=New-Object System.Windows.Forms.Button; $b.Text=$text; $b.Location=New-Object System.Drawing.Point($x,50); $b.Size=New-Object System.Drawing.Size($w,36)
    $b.BackColor=$color; $b.FlatStyle='Flat'; $b.Add_Click($action); $form.Controls.Add($b); return $b
  }
  $script:btnStart =Make-Btn 'Запустить'  20  130 ([System.Drawing.Color]::FromArgb(46,160,67))  { Do-Start }
  $script:btnOpen  =Make-Btn 'Открыть'    160 120 ([System.Drawing.Color]::FromArgb(99,102,241)) { $script:cfg=Load-Cfg; if($script:cfg.APP_PORT){ Show-Panel } }
  $script:btnStop  =Make-Btn 'Остановить' 290 120 ([System.Drawing.Color]::FromArgb(70,78,90))   { Do-Stop }
  $script:btnUpdate=Make-Btn 'Обновить'   420 120 ([System.Drawing.Color]::FromArgb(70,78,90))   { Do-Update }

  $script:lblStatus=New-Object System.Windows.Forms.Label; $script:lblStatus.Text='Готов'; $script:lblStatus.ForeColor=[System.Drawing.Color]::FromArgb(126,226,168)
  $script:lblStatus.Location=New-Object System.Drawing.Point(20,330); $script:lblStatus.Size=New-Object System.Drawing.Size(945,22); $form.Controls.Add($script:lblStatus)

  $script:pb=New-Object System.Windows.Forms.ProgressBar; $script:pb.Style='Marquee'; $script:pb.MarqueeAnimationSpeed=30
  $script:pb.Location=New-Object System.Drawing.Point(20,600); $script:pb.Size=New-Object System.Drawing.Size(945,8); $script:pb.Visible=$false; $script:pb.Anchor='Bottom,Left,Right'; $form.Controls.Add($script:pb)

  $script:txtLog=New-Object System.Windows.Forms.TextBox; $script:txtLog.Multiline=$true; $script:txtLog.ReadOnly=$true; $script:txtLog.ScrollBars='Vertical'
  $script:txtLog.BackColor=[System.Drawing.Color]::FromArgb(13,17,23); $script:txtLog.ForeColor=[System.Drawing.Color]::Gainsboro; $script:txtLog.Font=New-Object System.Drawing.Font('Consolas',9)
  $script:txtLog.Location=New-Object System.Drawing.Point(20,356); $script:txtLog.Size=New-Object System.Drawing.Size(945,240); $script:txtLog.Anchor='Top,Bottom,Left,Right'; $form.Controls.Add($script:txtLog)

  $script:timer=New-Object System.Windows.Forms.Timer; $script:timer.Interval=300; $script:timer.Add_Tick({Pump})

  Log 'Сборка 24 — git-деплой, база аккаунтов сохраняется'
  if ($cfg0.SRV_HOST){ Switch-Mode $true; Log ("Сервер: {0}. «Запустить» — подтянет последнюю версию и откроет." -f $cfg0.SRV_HOST) }
  else { Switch-Mode $false; Log 'Введи IP и пароль сервера, затем «Установить и запустить».' }

  $form.Add_FormClosing({ Stop-Tunnel })
  [void]$form.ShowDialog()
}
catch {
  $msg="Ошибка окна: $($_.Exception.Message)`n`n$($_.ScriptStackTrace)"
  try { $msg | Set-Content -Path (Join-Path $script:root 'launcher-error.log') -Encoding UTF8 } catch {}
  [System.Windows.Forms.MessageBox]::Show($msg,'TG Dispatcher — ошибка')
}
