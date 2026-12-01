targetScope = 'resourceGroup'

// Azure deployment output shares the public root and pinned references across operators.
param initialReference object

output reference object = initialReference
