# Azure Container Registryの容量

[3環境の初期配備値](../environment-capacity.md)

新規構築時の名前は `cr<compact>app`。環境名と製品名からハイフンを除いて連結した値を `<compact>` に入れる。どちらも1文字の場合でも合計7文字で、[ACRの最小長5文字](https://learn.microsoft.com/azure/azure-resource-manager/management/resource-name-rules#microsoftcontainerregistry)を満たす。名前は Azure 全体で一意である必要がある。

既存のレジストリは自動で改名されない。別のレジストリを作成した場合や同名で再作成した場合は、以前のビルド記録を流用せず、配備先のレジストリでイメージを準備する。

全環境Premium、1レジストリ。閉域から最大のイメージをビルドしてpushし、新旧リビジョンの同時pull、起動時間、転送量、429を計測する。稼働・ロールバックに必要なdigestの保管量を計画する。 [ACRのSKUと制限](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-skus)
