<#
.SYNOPSIS
  Find the processes listening on a local TCP port.

.DESCRIPTION
  Get-NetTCPConnection reports a free port as a "not found" error, so that one
  error means "free", not "query failed". Any other error, or a missing
  cmdlet, falls back to netstat, called by its full path because the PATH of
  the shell that launched Studio may not include System32.

  Dot-source this file; it defines functions only.
#>

function Get-ListeningProcessIds {
  param([int]$LocalPort)

  $answered = $false
  $procIds = $null
  if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    $queryErrors = $null
    $connections = Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction SilentlyContinue -ErrorVariable queryErrors
    $failures = @($queryErrors | Where-Object { $_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*' })
    if ($failures.Count -eq 0) {
      $answered = $true
      $procIds = $connections | Select-Object -ExpandProperty OwningProcess -Unique
    }
  }
  if (-not $answered) {
    $netstat = Join-Path $env:SystemRoot "System32\netstat.exe"
    $procIds = & $netstat -ano | Select-String ":$LocalPort\s+.*LISTENING" |
      ForEach-Object { ($_ -split '\s+')[-1] } | Sort-Object -Unique
  }

  return $procIds | Where-Object { $_ -and $_ -ne 0 } | ForEach-Object { [int]$_ }
}
