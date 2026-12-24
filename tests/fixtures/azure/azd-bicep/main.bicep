// Azure-Samples style azd template: a list of deployments drives a loop.
@description('Model deployments to create')
param deployments array = [
  {
    name: 'chat'
    model: {
      format: 'OpenAI'
      name: 'gpt-4o'
      version: '2024-05-13'
    }
    sku: {
      name: 'GlobalStandard'
      capacity: 30
    }
  }
  {
    name: 'embed'
    model: {
      format: 'OpenAI'
      name: 'text-embedding-3-large'
      version: '1'
    }
    sku: {
      name: 'Standard'
      capacity: 10
    }
  }
]

param accountName string = 'acct-${uniqueString(resourceGroup().id)}'

resource account 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: accountName
  location: resourceGroup().location
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  properties: {
    customSubDomainName: accountName
  }
}

// One deployment per entry; the braces in the string below must not confuse the parser.
@batchSize(1)
resource deployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = [for d in deployments: {
  parent: account
  name: d.name
  properties: {
    model: d.model
  }
  sku: d.sku
}]

output label string = 'deployed {count} models'
