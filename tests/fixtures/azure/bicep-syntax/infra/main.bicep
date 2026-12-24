targetScope = 'resourceGroup'

import * as naming from 'naming.bicep'
type deploymentType = { name: string }
func label(prefix string) string => '${prefix}-x'

#disable-next-line BCP036
param chatModelName string = ''
param chatModelVersion string = ''
param embeddingModelName string = ''
param embeddingDeploymentVersion string

var chatGpt = {
  modelName: !empty(chatModelName) ? chatModelName : 'gpt-4o'
  deploymentVersion: !empty(chatModelVersion)
    ? chatModelVersion
    : '2024-08-06'
}
var embedding = {
  modelName: embeddingModelName ?? 'text-embedding-3-large'
  deploymentVersion: (embeddingModelName == 'text-embedding-ada-002' ? '2' : '1')
}
var visionEndpoint = useVision ? vision!.outputs.endpoint : ''
var names = map(chatDeployments, d => d.name)

@description('Chat and embedding deployments')
var chatDeployments = [
  {
    name: chatGpt.modelName
    model: {
      format: 'OpenAI'
      name: chatGpt.modelName
      version: chatGpt.deploymentVersion
    }
    sku: { name: 'GlobalStandard', capacity: 10 }
  }
]

module openAi 'core/ai/cognitiveservices.bicep' = if (createOpenAi) {
  name: 'openai'
  params: {
    deployments: [
      {
        name: 'embed'
        model: { format: 'OpenAI', name: embedding.modelName, version: embedding.deploymentVersion }
        sku: { name: 'Standard', capacity: 5 }
      }
    ]
  }
}

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'acct'
}

resource dep 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = [for d in chatDeployments: {
  parent: account
  name: d.name
  properties: {
    model: {
      format: d.model.format
      name: d.model.name
      version: d.model.version
    }
    raiPolicyName: d.?raiPolicyName
  }
  sku: d.?sku ?? { name: 'Standard', capacity: 1 }
}]
