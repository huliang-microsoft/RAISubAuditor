[CmdletBinding()]
param(
    [string]$SubscriptionId = 'c920e969-c175-44e3-a64b-d3009bafe279',
    [string]$ResourceGroup = 'rai-devsub-monitor-rg',
    [string]$Location = 'eastus2',
    [string[]]$Recipient = 'coreairaifte@microsoft.com',
    [string]$ScanConfigPath = (Join-Path $PSScriptRoot 'monitor-config.json'),
    [switch]$ConfigureScanPermissions,
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')]
    [string]$ImageTag = (Get-Date -AsUTC -Format 'yyyyMMddTHHmmssZ'),
    [switch]$UpdateOnly
)

$ErrorActionPreference = 'Stop'
$scanConfig = Get-Content -LiteralPath $ScanConfigPath -Raw | ConvertFrom-Json -AsHashtable
if (-not $scanConfig.subscriptions -or $scanConfig.subscriptions.Count -eq 0) {
    throw 'Scan configuration must include at least one subscription'
}
$seenSubscriptions = @{}
foreach ($subscription in $scanConfig.subscriptions) {
    $parsedId = [guid]::Empty
    if (-not [guid]::TryParseExact($subscription.id, 'D', [ref]$parsedId)) {
        throw 'Scan subscription IDs must be UUIDs'
    }
    $subscription.id = $parsedId.ToString()
    if ($seenSubscriptions.ContainsKey($subscription.id)) { throw 'Duplicate scan subscription ID' }
    $seenSubscriptions[$subscription.id] = $true
}
$scanConfigJson = ConvertTo-Json -InputObject $scanConfig -Depth 12 -Compress
function ConvertTo-RecipientList {
    param([object[]]$Source, [string]$Field)
    if (@($Source | Where-Object { $_ -isnot [string] }).Count -gt 0) { throw "$Field must be an email address string or an array of strings" }
    $addresses = [System.Collections.Generic.List[string]]::new()
    foreach ($address in @($Source | ForEach-Object { "$_" -split '[;,]' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })) {
        if ($address -notmatch '^[^@\s;,<>"'']+@[^@\s;,<>"'']+\.[^@\s;,<>"'']+$') { throw "Invalid $Field email address: $address" }
        if (-not ($addresses | Where-Object { $_ -ieq $address })) { $addresses.Add($address) }
    }
    if ($addresses.Count -eq 0) { throw "$Field must contain at least one email address" }
    return $addresses -join ';'
}

# Report recipients: monitor-config.json email_to, else -Recipient.
$recipientList = if ($scanConfig.ContainsKey('email_to')) { ConvertTo-RecipientList @($scanConfig.email_to) 'email_to' } else { ConvertTo-RecipientList $Recipient 'Recipient' }
# Failed-run alert recipients (action group "monitor-owner" receivers): monitor_owners, else the report recipients.
$ownerList = if ($scanConfig.ContainsKey('monitor_owners')) { ConvertTo-RecipientList @($scanConfig.monitor_owners) 'monitor_owners' } else { $recipientList }
$suffix = ($SubscriptionId.Replace('-', '').Substring(0, 8))
$acr = "raidevmon$suffix"
$storage = "raidevmon$suffix"
$workspace = 'rai-devsub-monitor-law'
$environment = 'rai-devsub-monitor-env'
$job = 'rai-devsub-monitor-job'
$workflow = 'rai-devsub-monitor-email'
$identityId = '/subscriptions/c920e969-c175-44e3-a64b-d3009bafe279/resourceGroups/raiglobaldev/providers/Microsoft.ManagedIdentity/userAssignedIdentities/raiuai'
$identityClientId = '309f79d6-3efe-447f-823e-eaf5ad13431c'
$identityPrincipalId = '51ebd3d6-b37b-4a7a-9343-500a0406aede'

function Invoke-AzCli {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & az @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI failed with exit code $LASTEXITCODE while running az $($Arguments[0])"
    }
}

Invoke-AzCli account set --subscription $SubscriptionId
if ($ConfigureScanPermissions) {
    foreach ($subscription in $scanConfig.subscriptions) {
        foreach ($role in @('Reader', 'Cost Management Reader')) {
            Invoke-AzCli role assignment create --assignee-object-id $identityPrincipalId --assignee-principal-type ServicePrincipal --role $role --scope "/subscriptions/$($subscription.id)" --output none
        }
    }
}
if ($UpdateOnly) {
    Invoke-AzCli containerapp job show --resource-group $ResourceGroup --name $job --output none
}
else {
    foreach ($provider in @('Microsoft.App', 'Microsoft.OperationalInsights', 'Microsoft.Storage', 'Microsoft.ContainerRegistry', 'Microsoft.Logic', 'Microsoft.Web', 'Microsoft.Insights')) {
        Invoke-AzCli provider register --namespace $provider --wait
    }

    Invoke-AzCli group create --name $ResourceGroup --location $Location --output none
    Invoke-AzCli monitor log-analytics workspace create --resource-group $ResourceGroup --workspace-name $workspace --location $Location --retention-time 30 --output none
    $lawId = Invoke-AzCli monitor log-analytics workspace show --resource-group $ResourceGroup --workspace-name $workspace --query customerId --output tsv
    $lawKey = Invoke-AzCli monitor log-analytics workspace get-shared-keys --resource-group $ResourceGroup --workspace-name $workspace --query primarySharedKey --output tsv

    Invoke-AzCli storage account create --resource-group $ResourceGroup --name $storage --location $Location --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 --allow-blob-public-access false --allow-shared-key-access false --output none
    Invoke-AzCli rest --method put --uri "https://management.azure.com/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.Storage/storageAccounts/$storage/blobServices/default/containers/reports?api-version=2023-05-01" --body '{\"properties\":{\"publicAccess\":\"None\"}}' --output none
    $storageId = Invoke-AzCli storage account show --resource-group $ResourceGroup --name $storage --query id --output tsv
    Invoke-AzCli role assignment create --assignee-object-id $identityPrincipalId --assignee-principal-type ServicePrincipal --role 'Storage Blob Data Contributor' --scope $storageId --output none

    Invoke-AzCli acr create --resource-group $ResourceGroup --name $acr --location $Location --sku Basic --admin-enabled false --output none
    Invoke-AzCli containerapp env create --resource-group $ResourceGroup --name $environment --location $Location --logs-workspace-id $lawId --logs-workspace-key $lawKey --output none
    $lawKey = $null
}

# Streaming build logs crashes the Windows Azure CLI on non-cp1252 output, so wait without logs and check status.
$buildStatus = Invoke-AzCli acr build --registry $acr --image "rai-devsub-monitor:$ImageTag" --no-logs --query status --output tsv $PSScriptRoot
if ($buildStatus -ne 'Succeeded') {
    throw "Image build finished with status '$buildStatus'; inspect it with: az acr task list-runs --registry $acr --top 1"
}
$createConnection = (-not $UpdateOnly).ToString().ToLowerInvariant()
Invoke-AzCli deployment group create --resource-group $ResourceGroup --template-file (Join-Path $PSScriptRoot 'logicapp.bicep') --parameters workflowName=$workflow createConnection=$createConnection --output none

$callback = Invoke-AzCli rest --method post --uri "https://management.azure.com/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.Logic/workflows/$workflow/triggers/receive_report/listCallbackUrl?api-version=2019-05-01" --query value --output tsv

$existing = az containerapp job show --resource-group $ResourceGroup --name $job --query name --output tsv 2>$null
# One value for ACA's retry limit and the job's JOB_RETRY_LIMIT: the job defers "Failed" notices to its last attempt.
$replicaRetryLimit = 2
if (-not $existing) {
    if ($UpdateOnly) { throw 'UpdateOnly requires an existing job' }
    Invoke-AzCli containerapp job create --resource-group $ResourceGroup --name $job --environment $environment --trigger-type Schedule --cron-expression '0 15 * * 1' --replica-timeout 21600 --replica-retry-limit $replicaRetryLimit --parallelism 1 --replica-completion-count 1 --image "$acr.azurecr.io/rai-devsub-monitor:$ImageTag" --registry-server "$acr.azurecr.io" --mi-user-assigned $identityId --registry-identity $identityId --cpu 0.5 --memory 1Gi --output none
}

# Use ARM JSON rather than az.cmd for the signed callback URL: its ampersands are
# otherwise interpreted as command separators on Windows.
$armToken = Invoke-AzCli account get-access-token --resource 'https://management.azure.com/' --query accessToken --output tsv
$headers = @{ Authorization = "Bearer $armToken" }
$secrets = @(@{ name = 'logic-trigger'; value = $callback })
$containerEnvironment = @(
    @{ name = 'AZURE_CLIENT_ID'; value = $identityClientId }
    @{ name = 'SCAN_CONFIG_JSON'; value = $scanConfigJson }
    @{ name = 'COST_THRESHOLD_USD'; value = '100' }
    @{ name = 'COST_CACHE_HOURS'; value = '4' }
    @{ name = 'JOB_RETRY_LIMIT'; value = "$replicaRetryLimit" }
    @{ name = 'EMAIL_TO'; value = $recipientList }
    @{ name = 'STORAGE_ACCOUNT'; value = $storage }
    @{ name = 'REPORT_CONTAINER'; value = 'reports' }
    @{ name = 'LOGIC_APP_TRIGGER_URL'; secretRef = 'logic-trigger' }
)
if ($env:AZURE_DEVOPS_PAT) {
    $secrets += @{ name = 'azure-devops-pat'; value = $env:AZURE_DEVOPS_PAT }
    $containerEnvironment += @{ name = 'AZURE_DEVOPS_PAT'; secretRef = 'azure-devops-pat' }
}
$payload = @{
    properties = @{
        configuration = @{
            secrets = $secrets
            replicaTimeout = 21600
            replicaRetryLimit = $replicaRetryLimit
            triggerType = 'Schedule'
            scheduleTriggerConfig = @{ cronExpression = '0 15 * * 1'; parallelism = 1; replicaCompletionCount = 1 }
        }
        template = @{
            containers = @(@{
                name = $job
                image = "$acr.azurecr.io/rai-devsub-monitor:$ImageTag"
                resources = @{ cpu = 0.5; memory = '1Gi' }
                env = $containerEnvironment
            })
        }
    }
} | ConvertTo-Json -Depth 12
try {
    Invoke-RestMethod -Method Patch -Uri "https://management.azure.com/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.App/jobs/$job`?api-version=2024-03-01" -Headers $headers -ContentType 'application/json' -Body $payload | Out-Null
}
finally {
    $callback = $null
    $armToken = $null
    $payload = $null
    $headers = $null
    $secrets = $null
    $containerEnvironment = $null
}

Invoke-AzCli deployment group create --resource-group $ResourceGroup --template-file (Join-Path $PSScriptRoot 'alerts.bicep') --parameters jobName=$job recipients=$ownerList --output none

Write-Host "Deployment complete: rai-devsub-monitor:$ImageTag. For a first deployment, authorize 'office365' in Azure Portal. To run:"
Write-Host "az containerapp job start --subscription $SubscriptionId --resource-group $ResourceGroup --name $job"