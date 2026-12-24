param useA bool = true
param useB bool = false

var flatUnused = { modelName: 'gpt-4o', deploymentVersion: '2024-05-13' }
var shared = { modelName: 'gpt-4o-mini', deploymentVersion: '2024-07-18' }
var conditional = if (useA) { name: 'ifval', model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-08-06' } }

var deps = concat(
  [ { name: shared.modelName, model: { format: 'OpenAI', name: shared.modelName, version: shared.deploymentVersion } } ],
  useA
    ? [ { name: 'inTrue', model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-08-06' } } ]
    : [],
  useB ? [] : [ { name: 'inFalse', model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } } ],
  useA
    ? (useB ? [] : [ { name: 'nestedInner', model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-11-20' } } ])
    : []
)
