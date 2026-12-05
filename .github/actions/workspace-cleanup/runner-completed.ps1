$ErrorActionPreference = 'Stop'
$node = Join-Path $PSScriptRoot '../externals/node24/bin/node.exe'
$script = Join-Path $PSScriptRoot 'cleanup.cjs'
& $node $script --runner-hook
exit $LASTEXITCODE
