// modules/natgateway.bicep
param name string
param location string

resource publicIp 'Microsoft.Network/publicIPAddresses@2023-06-01' = {
  name: 'pip-${name}'
  location: location
  tags: { project: 'bookbot' }
  sku: { name: 'Standard' }
  properties: { publicIPAllocationMethod: 'Static' }
}

resource natGateway 'Microsoft.Network/natGateways@2023-06-01' = {
  name: name
  location: location
  tags: { project: 'bookbot' }
  sku: { name: 'Standard' }
  properties: {
    idleTimeoutInMinutes: 4
    publicIpAddresses: [{ id: publicIp.id }]
  }
}

output natGatewayId string = natGateway.id
output staticPublicIp string = publicIp.properties.ipAddress
