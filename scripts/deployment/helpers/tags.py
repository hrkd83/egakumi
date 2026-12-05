"""配備資源へ付ける共通タグと、利用者指定タグの境界を定める。"""

_MANAGED_KEYS = {"azd-product", "product", "environment", "deployment", "module", "azd-env-name", "layer"}


def custom_resource_tags(tags: dict[str, str], product: str) -> dict[str, str]:
    return {
        ("purpose" if key.casefold() == "purpose" else key): value for key, value in tags.items()
        if key.casefold() not in _MANAGED_KEYS
        and (key.casefold() != "purpose" or value.casefold() != product.casefold())
    }


def managed_resource_tags(config: dict, module: str, *, deployment: str = "bicep") -> dict[str, str]:
    return {
        "azd-product": config["productName"],
        "azd-env-name": config["environmentName"],
        "deployment": deployment,
        "module": module,
    }


def resource_tags(config: dict, module: str, *, deployment: str = "bicep") -> dict[str, str]:
    return {
        **custom_resource_tags(config.get("tags", {}), config["productName"]),
        **managed_resource_tags(config, module, deployment=deployment),
    }
