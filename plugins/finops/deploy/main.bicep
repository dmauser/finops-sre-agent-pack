// FinOps SRE Agent — infrastructure (phase 1 of deploy.sh).
// Creates the resource group, the SRE Agent with its identity/monitoring, and the read-only
// subscription RBAC the FinOps skills need. Phase 2 (plugin, subagent, scheduled tasks) runs
// against the agent data plane from deploy.sh -> install-api.sh.
//
// Role assignments made for the agent identity:
//   - this file, subscription scope: Reader, Monitoring Reader, Log Analytics Reader and
//     Cost Management Reader (all read-only);
//   - agent.bicep, the agent resource: Reader;
//   - agent.bicep, the agent's resource group only: Monitoring Contributor. This is the one
//     write-capable role in the deployment (standard SRE Agent monitoring setup). No FinOps
//     skill uses it and the finops-investigator subagent has no Azure write tool.
// agent.bicep also gives the deploying identity SRE Agent Administrator on the agent.
//
//   az deployment sub create -l <region> -f main.bicep \
//     -p agentName=<name> resourceGroupName=<rg> location=<region> deployerObjectId=<oid>

targetScope = 'subscription'

@description('SRE Agent name.')
param agentName string = 'sre-finops-demo'

@description('Resource group for the agent (created if missing).')
param resourceGroupName string = 'SRE-FinOps-Demo'

@description('Azure region (must be an SRE Agent region, e.g. eastus2, centralus, swedencentral, uksouth, australiaeast).')
param location string = 'centralus'

@description('Object ID of the deploying identity (az ad signed-in-user show --query id -o tsv).')
param deployerObjectId string

@allowed(['User', 'ServicePrincipal', 'Group'])
param deployerPrincipalType string = 'User'

@description('Grant the agent identity Reader, Monitoring Reader, Log Analytics Reader and Cost Management Reader on this subscription.')
param assignSubscriptionRoles bool = true

param tags object = {
  workload: 'finops-sre-agent'
}

var roles = [
  'acdd72a7-3385-48ef-bd42-f606fba81ae7' // Reader
  '43d0d8ad-25c7-4714-9337-8ba259a9fe05' // Monitoring Reader
  '73c42c96-874c-492b-b04d-ab87d138a893' // Log Analytics Reader
  '72fafb9e-0641-4937-9268-a91bfd8191a3' // Cost Management Reader
]

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
  tags: tags
}

module agent 'agent.bicep' = {
  name: 'finops-sre-agent-${uniqueString(agentName)}'
  scope: rg
  params: {
    agentName: agentName
    location: location
    managedResources: [subscription().id]
    deployerObjectId: deployerObjectId
    deployerPrincipalType: deployerPrincipalType
    tags: tags
  }
}

resource subRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for roleId in roles: if (assignSubscriptionRoles) {
  name: guid(subscription().id, resourceGroupName, agentName, roleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
    principalId: agent.outputs.identityPrincipalId
    principalType: 'ServicePrincipal'
  }
}]

output agentId string = agent.outputs.agentId
output identityId string = agent.outputs.identityId
output identityPrincipalId string = agent.outputs.identityPrincipalId
output resourceGroupName string = rg.name
