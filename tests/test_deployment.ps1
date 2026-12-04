$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path $PSScriptRoot -Parent

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Read-Template([string]$Name) {
    $compiled = az bicep build --file (Join-Path $root $Name) --stdout
    if ($LASTEXITCODE -ne 0) { throw "Bicep compilation failed: $Name" }
    return $compiled | ConvertFrom-Json -AsHashtable
}

$logic = Read-Template 'logicapp.bicep'
$workflow = $logic.resources | Where-Object type -EQ 'Microsoft.Logic/workflows'
$actions = $workflow.properties.definition.actions
Assert-True (($actions.confirm_sent.runAfter.send_email -join ',') -eq 'Succeeded') 'Success response must depend on email success'
Assert-True ($actions.confirm_sent.inputs.statusCode -eq 200) 'Success response must be HTTP 200'
Assert-True ($actions.confirm_sent.inputs.body.status -eq 'Sent') 'Success must acknowledge Sent'
Assert-True ($actions.confirm_sent.inputs.body.runId -eq '@triggerBody()?[''runId'']') 'Success must echo runId'
Assert-True ($actions.report_failure.inputs.statusCode -eq 502) 'Failure must reach the caller'
Assert-True ($actions.report_failure.runAfter.send_email -contains 'Failed') 'Failed email must be handled'
Assert-True ($actions.report_failure.runAfter.send_email -contains 'TimedOut') 'Timed out email must be handled'
Assert-True ($workflow.properties.definition.triggers.receive_report.inputs.schema.required -contains 'runId') 'runId must be required'

$alerts = Read-Template 'alerts.bicep'
$alert = $alerts.resources | Where-Object type -EQ 'Microsoft.Insights/metricAlerts'
$criterion = $alert.properties.criteria.allOf[0]
Assert-True ($alert.properties.enabled) 'Failure alert must be enabled'
Assert-True ($criterion.metricName -eq 'Executions') 'Alert must watch job executions'
Assert-True ($criterion.dimensions[0].values[0] -ceq 'Failed') 'Alert must select the verified Failed state'
$group = $alerts.resources | Where-Object type -EQ 'Microsoft.Insights/actionGroups'
Assert-True ($null -ne ($group.properties.copy | Where-Object name -EQ 'emailReceivers')) 'Failure alert needs an independent email receiver'

$tokens = $null
$parseErrors = $null
$deployment = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'deploy.ps1'), [ref]$tokens, [ref]$parseErrors)
Assert-True ($parseErrors.Count -eq 0) 'Deployment PowerShell syntax must be valid'
$recipient = $deployment.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'Recipient' }
Assert-True ($recipient.DefaultValue.SafeGetValue() -ceq 'coreairaifte@microsoft.com') 'Default report and alert recipient must be the FTE group'
Assert-True ($actions.send_email.inputs.body.To -eq '@triggerBody()?[''to'']') 'Report email must use the configured recipient'
Assert-True ($alerts.parameters.ContainsKey('recipients')) 'Failure alert must accept the configured recipient list'
$receiverCopy = $group.properties.copy | Where-Object name -EQ 'emailReceivers'
Assert-True ($null -ne $receiverCopy -and $receiverCopy.input.emailAddress.Contains('recipientList')) 'Failure alert must email every configured recipient'
$config = Get-Content -LiteralPath (Join-Path $root 'monitor-config.json') -Raw | ConvertFrom-Json -AsHashtable
Assert-True (@($config.email_to) -contains 'coreairaifte@microsoft.com') 'Default recipient list must include the FTE group'
Assert-True (@($config.monitor_owners) -contains 'coreairaifte@microsoft.com') 'Default failure-alert owners must include the FTE group'
Assert-True ($config.subscriptions.Count -eq 4) 'Default scan must cover the existing and three added subscriptions'
foreach ($id in @('c920e969-c175-44e3-a64b-d3009bafe279', 'f92fab0a-38b9-44ed-b800-2ed55fa1b9d9', 'c830bb7a-83f5-45e3-81fc-3c2053e7d16f', 'c09db252-0fb9-4669-bada-906e110ddd9b')) {
    Assert-True ($config.subscriptions.id -contains $id) "Missing default subscription $id"
}
Assert-True ($config.repositories.Count -eq 5) 'Default repository search must cover the five configured repositories'
Assert-True $config.usage_enabled 'Default configuration must enable usage reports'
$source = $deployment.Extent.Text
Assert-True ($source.Contains("name = 'SCAN_CONFIG_JSON'; value = " + '$scanConfigJson')) 'Job must receive the selected scan configuration'
Assert-True (-not $source.Contains("name = 'SUBSCRIPTION_ID'")) 'Hosting subscription must not override configured scan subscriptions'
Assert-True ($source.Contains("name = 'AZURE_DEVOPS_PAT'; secretRef = 'azure-devops-pat'")) 'Optional PAT must be a secret reference'
$permissions = $deployment.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'ConfigureScanPermissions' }
Assert-True ($null -ne $permissions -and $null -eq $permissions.DefaultValue) 'Cross-subscription role grants must be opt-in'
$docker = Get-Content -LiteralPath (Join-Path $root 'Dockerfile') -Raw
Assert-True ($docker.Contains('COPY monitor.py config.py repositories.py monitor-config.json ./')) 'Image must include the scanner, configuration and repository search modules'

# Execute the update path with Azure calls replaced, so payload wiring is tested without deployment.
$global:raiMonitorTestCliCalls = [System.Collections.Generic.List[object]]::new()
$global:raiMonitorTestPatchedJob = $null
function az {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    $global:raiMonitorTestCliCalls.Add($Arguments)
    $global:LASTEXITCODE = 0
    if ($Arguments -contains 'listCallbackUrl?api-version=2019-05-01') {
        throw 'Callback must be passed as a URI, not a separate command'
    }
    if (($Arguments -join ' ').Contains('listCallbackUrl?')) {
        return 'https://example.com/trigger?sig=fake&api-version=test'
    }
    if (($Arguments -join ' ').Contains('account get-access-token')) { return 'fake-arm-token' }
    if (($Arguments -join ' ').StartsWith('acr build')) {
        Assert-True ($Arguments -contains '--no-logs') 'Image build must not stream logs through the Windows console'
        return 'Succeeded'
    }
    if (($Arguments -join ' ').Contains('containerapp job show') -and $Arguments -contains '--query') {
        return 'rai-devsub-monitor-job'
    }
}
function Invoke-RestMethod {
    param($Method, $Uri, $Headers, $ContentType, $Body)
    Assert-True ($Method -eq 'Patch') 'Only the job update is expected in the mocked update path'
    $global:raiMonitorTestPatchedJob = $Body | ConvertFrom-Json -AsHashtable
}
$originalPat = $env:AZURE_DEVOPS_PAT
try {
    $env:AZURE_DEVOPS_PAT = 'fake-read-only-test-token'
    & (Join-Path $root 'deploy.ps1') -UpdateOnly -ConfigureScanPermissions -ImageTag 'test-config' -ScanConfigPath (Join-Path $root 'monitor-config.json')
    $jobProperties = $global:raiMonitorTestPatchedJob.properties
    $jobEnvironment = $jobProperties.template.containers[0].env
    $retrySetting = $jobEnvironment | Where-Object name -EQ 'JOB_RETRY_LIMIT'
    Assert-True ($null -ne $retrySetting -and $retrySetting.value -eq "$($jobProperties.configuration.replicaRetryLimit)") 'JOB_RETRY_LIMIT must match the ACA replica retry limit'
    $jsonSetting = $jobEnvironment | Where-Object name -EQ 'SCAN_CONFIG_JSON'
    $deployedConfig = $jsonSetting.value | ConvertFrom-Json -AsHashtable
    Assert-True ($deployedConfig.subscriptions.Count -eq 4) 'Serialized job configuration must retain all subscriptions'
    Assert-True ($deployedConfig.repositories.Count -eq 5) 'Serialized job configuration must retain all repositories'
    $emailSetting = $jobEnvironment | Where-Object name -EQ 'EMAIL_TO'
    Assert-True ($emailSetting.value -ceq 'coreairaifte@microsoft.com;suxi@microsoft.com;rai-team@service.microsoft.com') 'Fallback recipient must come from the configured list'
    $alertDeployment = @($global:raiMonitorTestCliCalls | Where-Object { $_ -contains 'deployment' -and ($_ -join ' ').Contains('alerts.bicep') })
    Assert-True ($alertDeployment.Count -eq 1 -and $alertDeployment[0] -contains 'recipients=coreairaifte@microsoft.com') 'Failure alert must use the configured recipient list'
    Assert-True (-not ($jobEnvironment | Where-Object name -EQ 'SUBSCRIPTION_ID')) 'Hosting ID must not replace the scan list'
    $patSetting = $jobEnvironment | Where-Object name -EQ 'AZURE_DEVOPS_PAT'
    Assert-True ($patSetting.secretRef -eq 'azure-devops-pat' -and -not $patSetting.ContainsKey('value')) 'PAT environment must reference a secret only'
    $grants = @($global:raiMonitorTestCliCalls | Where-Object { ($_ -join ' ').StartsWith('role assignment create') })
    Assert-True ($grants.Count -eq 8) 'Opt-in permission setup must grant the two read roles on all four subscriptions'
    foreach ($subscription in $deployedConfig.subscriptions) {
        $scopedGrants = @($grants | Where-Object { $_ -contains "/subscriptions/$($subscription.id)" })
        Assert-True ($scopedGrants.Count -eq 2) 'Read roles must use each configured subscription scope'
    }

    $global:raiMonitorTestCliCalls.Clear()
    Remove-Item Env:\AZURE_DEVOPS_PAT -ErrorAction SilentlyContinue
    & (Join-Path $root 'deploy.ps1') -UpdateOnly -ImageTag 'test-entra' -ScanConfigPath (Join-Path $root 'monitor-config.json')
    $jobEnvironment = $global:raiMonitorTestPatchedJob.properties.template.containers[0].env
    Assert-True (-not ($jobEnvironment | Where-Object name -EQ 'AZURE_DEVOPS_PAT')) 'Default update must use Entra authentication without a PAT'
    $grants = @($global:raiMonitorTestCliCalls | Where-Object { ($_ -join ' ').StartsWith('role assignment create') })
    Assert-True ($grants.Count -eq 0) 'Default update must not grant roles'

    $multiConfig = Join-Path ([System.IO.Path]::GetTempPath()) "rai-monitor-recipients-$([guid]::NewGuid()).json"
    try {
        $config.email_to = @('first@example.com', 'second@example.com; FIRST@example.com')
        $config.monitor_owners = @('owner1@example.com', 'owner2@example.com')
        ConvertTo-Json -InputObject $config -Depth 12 | Set-Content -LiteralPath $multiConfig -Encoding utf8
        $global:raiMonitorTestCliCalls.Clear()
        & (Join-Path $root 'deploy.ps1') -UpdateOnly -ImageTag 'test-recipients' -ScanConfigPath $multiConfig
        $emailSetting = $global:raiMonitorTestPatchedJob.properties.template.containers[0].env | Where-Object name -EQ 'EMAIL_TO'
        Assert-True ($emailSetting.value -ceq 'first@example.com;second@example.com') 'Recipient lists must be split, trimmed and deduplicated'
        $alertDeployment = @($global:raiMonitorTestCliCalls | Where-Object { ($_ -join ' ').Contains('alerts.bicep') })
        Assert-True ($alertDeployment[0] -contains 'recipients=owner1@example.com;owner2@example.com') 'Failure alert must email every configured monitor owner'

        $config.Remove('monitor_owners')
        ConvertTo-Json -InputObject $config -Depth 12 | Set-Content -LiteralPath $multiConfig -Encoding utf8
        $global:raiMonitorTestCliCalls.Clear()
        & (Join-Path $root 'deploy.ps1') -UpdateOnly -ImageTag 'test-owner-fallback' -ScanConfigPath $multiConfig
        $alertDeployment = @($global:raiMonitorTestCliCalls | Where-Object { ($_ -join ' ').Contains('alerts.bicep') })
        Assert-True ($alertDeployment[0] -contains 'recipients=first@example.com;second@example.com') 'Without monitor_owners, failure alerts must use the report recipients'
    }
    finally {
        Remove-Item -LiteralPath $multiConfig -ErrorAction SilentlyContinue
    }
}
finally {
    if ($null -eq $originalPat) { Remove-Item Env:\AZURE_DEVOPS_PAT -ErrorAction SilentlyContinue }
    else { $env:AZURE_DEVOPS_PAT = $originalPat }
    Remove-Item Function:\az
    Remove-Item Function:\Invoke-RestMethod
    Remove-Variable -Scope Global -Name raiMonitorTestCliCalls, raiMonitorTestPatchedJob
}
Write-Output 'Deployment checks passed: subscription configuration, secret references, image files, Logic App confirmation, failure alert and PowerShell syntax.'