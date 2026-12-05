@export()
var repositoryReaderRole = 'b93aa761-3e63-49ed-ac28-beffa264f7ac'

@export()
func repositoryReadCondition(repositories string[]) string => '((!(ActionMatches{\'Microsoft.ContainerRegistry/registries/repositories/content/read\'}) AND !(ActionMatches{\'Microsoft.ContainerRegistry/registries/repositories/metadata/read\'})) OR (${join(map(repositories, name => '@Request[Microsoft.ContainerRegistry/registries/repositories:name] StringEqualsIgnoreCase \'${name}\''), ' OR ')}))'
