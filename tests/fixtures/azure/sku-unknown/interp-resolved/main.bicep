var kind = 'Provisioned'
resource d 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'c'
  sku: { name: '${kind}Managed', capacity: 1 }
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
}
