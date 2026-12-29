FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY GatewayAuditRelay.csproj ./
RUN dotnet restore GatewayAuditRelay.csproj -p:FlatRelaySources=true
COPY *.cs ./
RUN dotnet publish GatewayAuditRelay.csproj --configuration Release --no-restore -p:FlatRelaySources=true --output /out

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /out ./
USER $APP_UID
EXPOSE 8080
ENTRYPOINT ["dotnet", "GatewayAuditRelay.dll"]
