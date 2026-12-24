param modelName string = 'gpt-4o'
param modelVersion string = '2024-05-13'

resource dep 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'overridable'
  properties: {
    model: { format: 'OpenAI', name: modelName, version: modelVersion }
  }
  sku: { name: 'Standard', capacity: 1 }
}
