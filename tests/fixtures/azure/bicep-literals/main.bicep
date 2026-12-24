param modelVersion string = '2024-08-06'
param deployConditional bool = true
var modelName = 'gpt-4o'
// A comment with a fake config: model: {name: 'gpt-4o', version: '2024-05-13'}
var braces = 'a { b } c'

resource account 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: 'acct-1'
  kind: 'OpenAI'
  properties: {}

  resource direct 'deployments' = {
    name: 'direct-literal'
    properties: {
      model: { format: 'OpenAI', name: 'gpt-4.1', version: '2025-04-14' }
      versionUpgradeOption: 'NoAutoUpgrade'
    }
    sku: { name: 'ProvisionedManaged', capacity: 100 }
  }
}

resource withVars 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: account
  name: 'var-based'
  properties: {
    model: { format: 'OpenAI', name: modelName, version: modelVersion }
  }
  sku: { name: 'GlobalBatch', capacity: 1 }
}

resource cond 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (deployConditional) {
  parent: account
  name: 'maybe'
  properties: {
    model: { format: 'OpenAI', name: 'gpt-5', version: '2025-08-07' }
  }
  sku: { name: 'GlobalStandard', capacity: 5 }
}
