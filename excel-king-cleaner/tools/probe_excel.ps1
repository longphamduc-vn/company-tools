<#
Excel KING Cleaner step 0 probe. Run on a Windows machine WITH Microsoft Excel installed.

What it does (all on COPIES in %TEMP%\kingcleaner_probe, macros force-disabled):
  1. AccessVBOM: does turning "Trust access to the VBA project" on take
     effect in an already running Excel, or only after a restart?
  2. Opens a copy of the given sample and records how Excel exposes the
     KING sheet / KING module (sheets, names, VBA components).
  3. Live removal on a second copy: removes ONLY the KING module and the
     KING sheet, saves in place while open, reopens and checks that every
     other sheet is byte-for-byte unchanged (formula fingerprint).
  4. Same live removal on a synthetic infected workbook (harmless code)
     made by the script itself.
At the end the original AccessVBOM value is restored and every Excel
process started by the script is closed. The original sample is never
modified.

Usage (close Excel first):
  powershell -ExecutionPolicy Bypass -File probe_excel.ps1 -Sample "C:\path\file.xlsb"
Send back: %TEMP%\kingcleaner_probe\probe_report.json
#>
param(
    [Parameter(Mandatory = $true)][string]$Sample
)

$ErrorActionPreference = 'Stop'
$work = Join-Path $env:TEMP 'kingcleaner_probe'
$report = [ordered]@{ started = (Get-Date).ToString('s'); machine = $env:COMPUTERNAME; steps = [ordered]@{} }

# Watches for VBA dialogs owned by EXCEL.EXE. "An error occurred while loading
# 'KING'" is answered Yes (as Excel KING Cleaner does); every dialog seen is recorded.
Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

public static class DialogWatcher {
    delegate bool EnumProc(IntPtr h, IntPtr p);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr p);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr h, EnumProc cb, IntPtr p);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] static extern IntPtr GetDlgItem(IntPtr h, int id);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);

    static readonly object Gate = new object();
    static readonly List<string> Events = new List<string>();
    static readonly HashSet<IntPtr> Seen = new HashSet<IntPtr>();
    static volatile bool running;

    static string Cls(IntPtr h) { var b = new StringBuilder(64); GetClassName(h, b, 64); return b.ToString(); }
    static string Txt(IntPtr h) { var b = new StringBuilder(512); GetWindowText(h, b, 512); return b.ToString(); }

    static void Scan() {
        EnumWindows(delegate (IntPtr h, IntPtr p) {
            if (!IsWindowVisible(h) || Cls(h) != "#32770") return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            string proc = "";
            try { proc = Process.GetProcessById((int)pid).ProcessName; } catch { }
            if (!proc.Equals("EXCEL", StringComparison.OrdinalIgnoreCase)) return true;
            lock (Gate) { if (Seen.Contains(h)) return true; Seen.Add(h); }
            var texts = new List<string>();
            EnumChildWindows(h, delegate (IntPtr c, IntPtr q) {
                if (Cls(c).Equals("Static", StringComparison.OrdinalIgnoreCase)) { var t = Txt(c); if (t.Length > 0) texts.Add(t); }
                return true; }, IntPtr.Zero);
            string msg = string.Join(" ", texts.ToArray());
            string action = "left open";
            if (Regex.IsMatch(Txt(h), "(?i)visual\\s+basic") && Regex.IsMatch(msg, "['\u2018\u201c\"]KING['\u2019\u201d\"]")
                && GetDlgItem(h, 6) != IntPtr.Zero) {
                PostMessage(h, 0x0111, (IntPtr)6, GetDlgItem(h, 6));
                action = "answered Yes";
            }
            lock (Gate) { Events.Add(DateTime.Now.ToString("HH:mm:ss") + " | " + Txt(h) + " | " + msg + " | " + action); }
            return true; }, IntPtr.Zero);
    }

    public static void Start() {
        running = true;
        var t = new Thread(delegate () { while (running) { try { Scan(); } catch { } Thread.Sleep(250); } });
        t.IsBackground = true; t.Start();
    }
    public static void Stop() { running = false; }
    public static string[] Take() { lock (Gate) { var a = Events.ToArray(); Events.Clear(); return a; } }
}
"@

function Save-Report {
    $path = Join-Path $work 'probe_report.json'
    $report | ConvertTo-Json -Depth 8 | Out-File -FilePath $path -Encoding utf8
    Write-Host "Report: $path"
}

function Get-Fingerprint($ws) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $text = ''
    try {
        $f = $ws.UsedRange.Formula
        if ($f -is [System.Array]) { $text = ($f | ForEach-Object { "$_" }) -join [char]31 } else { $text = "$f" }
    } catch { $text = "ERR:" + $_.Exception.Message }
    $hash = ($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text)) | ForEach-Object { $_.ToString('x2') }) -join ''
    $addr = ''
    try { $addr = $ws.UsedRange.Address() } catch {}
    return "$addr|$hash"
}

function Get-WorkbookDump($wb) {
    $d = [ordered]@{ name = $wb.Name; hasVBProject = $null; sheets = @(); names = @(); vba = @(); vbaError = $null }
    try { $d.hasVBProject = $wb.HasVBProject } catch {}
    foreach ($sh in $wb.Sheets) {
        $t = $null; try { $t = $sh.Type } catch {}
        $fp = $null; if ($sh.Name -ne 'KING') { $fp = Get-Fingerprint $sh }
        $d.sheets += [ordered]@{ name = $sh.Name; visible = $sh.Visible; type = $t; codeName = $sh.CodeName; fingerprint = $fp }
    }
    $d.nameCount = 0
    foreach ($n in $wb.Names) {
        $d.nameCount++
        $r = $null; try { $r = $n.RefersTo } catch {}
        if (("$r" -match 'KING') -or ($n.Name -match '^(Auto_Open|Auto_Close)')) {
            $d.names += [ordered]@{ name = $n.Name; refersTo = $r; visible = $n.Visible }
        }
    }
    try {
        foreach ($c in $wb.VBProject.VBComponents) {
            $lines = $null; try { $lines = $c.CodeModule.CountOfLines } catch { $lines = "ERR:" + $_.Exception.Message }
            $d.vba += [ordered]@{ name = $c.Name; type = $c.Type; lines = $lines }
        }
    } catch { $d.vbaError = $_.Exception.Message }
    return $d
}

function New-Excel {
    $xl = New-Object -ComObject Excel.Application
    $xl.Visible = $false
    $xl.DisplayAlerts = $false
    $xl.EnableEvents = $false
    $xl.AutomationSecurity = 3   # msoAutomationSecurityForceDisable
    return $xl
}

function Open-Workbook($xl, $path, [bool]$readOnly) {
    [void][DialogWatcher]::Take()
    $res = Open-WorkbookInner $xl $path $readOnly
    $res.dialogs = @([DialogWatcher]::Take())
    return $res
}

function Open-WorkbookInner($xl, $path, [bool]$readOnly) {
    $m = [Type]::Missing
    try {
        return @{ wb = $xl.Workbooks.Open($path, 0, $readOnly); mode = 'normal'; error = $null }
    } catch {
        $err = $_.Exception.Message
        try {
            # CorruptLoad = xlRepairFile (1) is the 15th argument
            $wb = $xl.Workbooks.Open($path, 0, $readOnly, $m, $m, $m, $m, $m, $m, $m, $m, $m, $m, $m, 1)
            return @{ wb = $wb; mode = 'repair'; error = $err }
        } catch {
            return @{ wb = $null; mode = 'failed'; error = $err + ' / repair: ' + $_.Exception.Message }
        }
    }
}

function Test-KingSheet($wb) {
    foreach ($sh in $wb.Sheets) { if ($sh.Name -eq 'KING') { return $true } }
    return $false
}

function Remove-KingLive($wb) {
    $r = [ordered]@{ savedBefore = $wb.Saved; module = 'not found'; sheet = [ordered]@{}; names = @(); savedAfter = $null; saveInPlace = $null; stillOpen = $null }
    # sheet first: the previous run showed the orphan KING sheet vanishes from
    # enumeration once the KING module is removed
    $r.sheet.presentAtStart = Test-KingSheet $wb
    $ks = $null
    try { $ks = $wb.Sheets.Item('KING'); $r.sheet.itemByName = 'ok' } catch { $r.sheet.itemByName = 'ERR:' + $_.Exception.Message }
    if ($ks) {
        try { $r.sheet.type = $ks.Type } catch { $r.sheet.type = 'ERR:' + $_.Exception.Message }
        try { $r.sheet.index = $ks.Index } catch { $r.sheet.index = 'ERR:' + $_.Exception.Message }
        try { $ks.Visible = -1; $r.sheet.makeVisible = 'ok' } catch { $r.sheet.makeVisible = 'ERR:' + $_.Exception.Message }
        try { $ks.Delete(); $r.sheet.delete = 'ok' } catch { $r.sheet.delete = 'ERR:' + $_.Exception.Message }
        if (Test-KingSheet $wb) {
            try { $wb.Application.DisplayAlerts = $false; $wb.Sheets.Item('KING').Delete(); $r.sheet.deleteRetry = 'ok' } catch { $r.sheet.deleteRetry = 'ERR:' + $_.Exception.Message }
        }
    }
    $r.sheet.presentAfterSheetDelete = Test-KingSheet $wb
    try {
        foreach ($c in @($wb.VBProject.VBComponents)) {
            if ($c.Name -eq 'KING' -and $c.Type -eq 1) {
                try { $wb.VBProject.VBComponents.Remove($c); $r.module = 'removed' } catch { $r.module = 'ERR:' + $_.Exception.Message }
            }
        }
    } catch { $r.module = 'VBProject ERR:' + $_.Exception.Message }
    $r.sheet.presentAfterModuleRemove = Test-KingSheet $wb
    foreach ($n in @($wb.Names)) {
        $ref = ''; try { $ref = $n.RefersTo } catch {}
        if ($ref -match "(^|[=\s,(+\-*/&:;])'?KING'?!") {
            $nm = $n.Name
            try { $n.Delete(); $r.names += "$nm removed" } catch { $r.names += "$nm ERR:" + $_.Exception.Message }
        }
    }
    $r.savedAfter = $wb.Saved
    try { $wb.Save(); $r.saveInPlace = 'ok' } catch { $r.saveInPlace = 'ERR:' + $_.Exception.Message }
    try { $null = $wb.FullName; $r.stillOpen = $true } catch { $r.stillOpen = $false }
    return $r
}

function Compare-Fingerprints($before, $after) {
    $diff = @()
    foreach ($s in $before.sheets) {
        if ($s.name -eq 'KING') { continue }
        $a = $after.sheets | Where-Object { $_.name -eq $s.name }
        if (-not $a) { $diff += "$($s.name): MISSING after"; continue }
        if ($a.fingerprint -ne $s.fingerprint) { $diff += "$($s.name): content changed" }
        if ($a.visible -ne $s.visible) { $diff += "$($s.name): visibility $($s.visible) -> $($a.visible)" }
    }
    return $diff
}

# ---------------------------------------------------------------- preflight
$m = $null
if ([System.Threading.Mutex]::TryOpenExisting('Local\KingCleaner.Tray', [ref]$m)) {
    Write-Host 'Excel KING Cleaner is running. Quit it first (tray icon > Thoat Excel KING Cleaner): it would work on the probe Excel too.' -ForegroundColor Yellow
    exit 3
}
if (Get-Process EXCEL -ErrorAction SilentlyContinue) {
    Write-Host 'Please close all Excel windows first (the probe changes AccessVBOM temporarily).' -ForegroundColor Yellow
    exit 2
}
$Sample = (Resolve-Path $Sample).Path
New-Item -ItemType Directory -Force -Path $work | Out-Null
$ext = [System.IO.Path]::GetExtension($Sample)

$probe = New-Excel
$ver = $probe.Version
$probe.Quit(); [void][Runtime.InteropServices.Marshal]::ReleaseComObject($probe); Start-Sleep 2
Get-Process EXCEL -ErrorAction SilentlyContinue | Stop-Process -Force
$report.excelVersion = $ver
$secKey = "HKCU:\Software\Microsoft\Office\$ver\Excel\Security"
$polKey = "HKCU:\Software\Policies\Microsoft\Office\$ver\Excel\Security"
New-Item -Force -Path $secKey -ErrorAction SilentlyContinue | Out-Null
$orig = (Get-ItemProperty -Path $secKey -Name AccessVBOM -ErrorAction SilentlyContinue).AccessVBOM
$report.accessVbomOriginal = $orig
$report.accessVbomPolicy = (Get-ItemProperty -Path $polKey -Name AccessVBOM -ErrorAction SilentlyContinue).AccessVBOM
$other = [ordered]@{}
foreach ($k in @("HKLM:\SOFTWARE\Microsoft\Office\$ver\Excel\Security",
                 "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Office\$ver\Excel\Security",
                 "HKLM:\SOFTWARE\Policies\Microsoft\Office\$ver\Excel\Security",
                 "HKLM:\SOFTWARE\Microsoft\Office\ClickToRun\REGISTRY\MACHINE\Software\Microsoft\Office\$ver\Excel\Security")) {
    $other[$k] = (Get-ItemProperty -Path $k -Name AccessVBOM -ErrorAction SilentlyContinue).AccessVBOM
}
$report.accessVbomOtherLocations = $other

[DialogWatcher]::Start()
try {
    # ------------------------------------------------ 1. AccessVBOM timing
    $s1 = [ordered]@{}
    Set-ItemProperty -Path $secKey -Name AccessVBOM -Value 0 -Type DWord
    $xl = New-Excel
    $wb = $xl.Workbooks.Add()
    try { $null = $wb.VBProject.VBComponents.Count; $s1.offAtStart = 'access OK (unexpected)' } catch { $s1.offAtStart = 'denied' }
    Set-ItemProperty -Path $secKey -Name AccessVBOM -Value 1 -Type DWord
    Start-Sleep 1
    try { $null = $wb.VBProject.VBComponents.Count; $s1.turnedOnWhileRunning = 'access OK -> takes effect immediately' } catch { $s1.turnedOnWhileRunning = 'denied -> needs Excel restart' }
    $wb2 = $xl.Workbooks.Add()
    try { $null = $wb2.VBProject.VBComponents.Count; $s1.newWorkbookSameExcel = 'access OK' } catch { $s1.newWorkbookSameExcel = 'denied' }
    Set-ItemProperty -Path $secKey -Name AccessVBOM -Value 0 -Type DWord
    Start-Sleep 1
    try { $null = $wb.VBProject.VBComponents.Count; $s1.turnedOffWhileRunning = 'still accessible' } catch { $s1.turnedOffWhileRunning = 'denied again' }
    $xl.Quit(); [void][Runtime.InteropServices.Marshal]::ReleaseComObject($xl); Start-Sleep 2
    $report.steps.accessVbom = $s1
    Set-ItemProperty -Path $secKey -Name AccessVBOM -Value 1 -Type DWord

    # ------------------------------------------------ 2. how Excel sees the sample
    $xl = New-Excel
    $copyA = Join-Path $work ("sample_readonly" + $ext)
    Copy-Item $Sample $copyA -Force
    $o = Open-Workbook $xl $copyA $true
    $s2 = [ordered]@{ openMode = $o.mode; openError = $o.error; dialogs = $o.dialogs; dump = $null }
    if ($o.wb) { $s2.dump = Get-WorkbookDump $o.wb; $o.wb.Close($false) }
    $report.steps.sampleAsSeenByExcel = $s2

    # ------------------------------------------------ 3. live removal on the sample copy
    $copyB = Join-Path $work ("sample_live_fix" + $ext)
    Copy-Item $Sample $copyB -Force
    $o = Open-Workbook $xl $copyB $false
    $s3 = [ordered]@{ openMode = $o.mode; openError = $o.error; dialogs = $o.dialogs }
    if ($o.wb) {
        $before = Get-WorkbookDump $o.wb
        $s3.removal = Remove-KingLive $o.wb
        $o.wb.Close($false)
        $o2 = Open-Workbook $xl $copyB $true
        $s3.reopenMode = $o2.mode; $s3.reopenError = $o2.error
        $s3.reopenDialogs = $o2.dialogs   # the key question: does the VBA error come back?
        if ($o2.wb) {
            $after = Get-WorkbookDump $o2.wb
            $s3.after = $after
            $s3.otherSheetsDiff = @(Compare-Fingerprints $before $after)
            $o2.wb.Close($false)
        }
    }
    $report.steps.sampleLiveFix = $s3

    # ------------------------------------------------ 4. synthetic infected workbook
    $s4 = [ordered]@{}
    $syn = Join-Path $work 'synthetic_infected.xlsb'
    if (Test-Path $syn) { Remove-Item $syn -Force }
    $wb = $null
    for ($i = 0; $i -lt 5 -and -not $wb; $i++) { try { $wb = $xl.Workbooks.Add() } catch {}; if (-not $wb) { Start-Sleep 1 } }
    if (-not $wb) { throw 'Workbooks.Add() returned nothing (Excel busy?)' }
    $s4.sheetsInNewWorkbook = $wb.Sheets.Count
    $wb.Sheets.Item(1).Name = 'Data'
    $wb.Sheets.Item(1).Range('A1').Value2 = 'WORKING'
    $wb.Sheets.Item(1).Range('B1').Formula = '=LEN(A1)'
    $s4.build = [ordered]@{}
    try {
        $vbp = $wb.VBProject
        $s4.build.vbProjectNull = ($null -eq $vbp)
        $m = $vbp.VBComponents.Add(1); $m.Name = 'KING'
        $m.CodeModule.AddFromString("Sub ck_files()`r`n    ' harmless test stub`r`nEnd Sub")
        $u = $vbp.VBComponents.Add(1); $u.Name = 'Module1'
        $u.CodeModule.AddFromString("Sub WORKING()`r`n    MsgBox ""KING is a word in this line""`r`nEnd Sub")
        $s4.build.modules = 'ok'
    } catch { $s4.build.modules = 'ERR:' + $_.Exception.Message }
    try {
        $king = $wb.Excel4MacroSheets.Add()
        $king.Name = 'KING'
        $king.Range('A1').Value2 = 'harmless'
        $king.Visible = 2   # xlSheetVeryHidden
        [void]$wb.Names.Add('Auto_Open', '=KING!$A$1')
        $s4.build.macroSheet = 'ok'
    } catch { $s4.build.macroSheet = 'ERR:' + $_.Exception.Message }
    $wb.SaveAs($syn, 50)
    $wb.Close($false)
    $o = Open-Workbook $xl $syn $false
    $before = Get-WorkbookDump $o.wb
    $s4.before = $before
    $s4.removal = Remove-KingLive $o.wb
    $o.wb.Close($false)
    $o = Open-Workbook $xl $syn $true
    $after = Get-WorkbookDump $o.wb
    $s4.after = $after
    $s4.otherSheetsDiff = @(Compare-Fingerprints $before $after)
    $s4.module1Kept = [bool]($after.vba | Where-Object { $_.name -eq 'Module1' -and $_.lines -ge 3 })
    $o.wb.Close($false)
    $report.steps.syntheticLiveFix = $s4

    $xl.Quit(); [void][Runtime.InteropServices.Marshal]::ReleaseComObject($xl)
}
catch {
    $report.fatal = $_.Exception.Message + ' @ ' + $_.InvocationInfo.PositionMessage
    Write-Host $report.fatal -ForegroundColor Red
}
finally {
    [DialogWatcher]::Stop()
    if ($null -eq $orig) { Remove-ItemProperty -Path $secKey -Name AccessVBOM -ErrorAction SilentlyContinue }
    else { Set-ItemProperty -Path $secKey -Name AccessVBOM -Value $orig -Type DWord }
    Start-Sleep 2
    Get-Process EXCEL -ErrorAction SilentlyContinue | Stop-Process -Force
    $report.finished = (Get-Date).ToString('s')
    Save-Report
}
