"""
JAVDB API 库（PEP 562 按需延迟导出，避免 GUI 启动时无谓加载未使用的旧模块与循环导入）。
"""
import importlib

_LAZY_EXPORTS = {
    # 核心类
    'JavdbAPI': ('javdb_api', 'JavdbAPI'),
    # 适配器
    'AdapterFactory': ('lib.adapter_factory', 'AdapterFactory'),
    'BaseAdapter': ('lib.base_adapter', 'BaseAdapter'),
    'JavdbAdapter': ('lib.javdb_adapter', 'JavdbAdapter'),
    'JavbusAdapter': ('lib.javbus_adapter', 'JavbusAdapter'),
    # 外部 API 接口
    'search_actor_works': ('lib.external_api', 'search_actor_works'),
    'get_video_detail': ('lib.external_api', 'get_video_detail'),
    'download_video_images': ('lib.external_api', 'download_video_images'),
    'search_videos_by_tags': ('lib.external_api', 'search_videos_by_tags'),
    'get_user_lists': ('lib.external_api', 'get_user_lists'),
    'get_list_works': ('lib.external_api', 'get_list_works'),
    'login': ('lib.external_api', 'login'),
    'search_videos': ('lib.external_api', 'search_videos'),
    'get_video_by_code': ('lib.external_api', 'get_video_by_code'),
    'get_movie_magnets': ('lib.external_api', 'get_movie_magnets'),
    'search_actor': ('lib.external_api', 'search_actor'),
    'get_actor_works': ('lib.external_api', 'get_actor_works'),
    'get_tag_works': ('lib.external_api', 'get_tag_works'),
    'search_by_tags': ('lib.external_api', 'search_by_tags'),
    'convert_to_standard_format': ('lib.external_api', 'convert_to_standard_format'),
    'get_stats': ('lib.external_api', 'get_stats'),
    'get_supported_platforms': ('lib.external_api', 'get_supported_platforms'),
    'set_default_platform': ('lib.external_api', 'set_default_platform'),
    'get_adapter': ('lib.external_api', 'get_adapter'),
    # 工具类
    'CryptoUtils': ('lib.crypto_utils', 'CryptoUtils'),
    'DEFAULT_KEY': ('lib.crypto_utils', 'DEFAULT_KEY'),
    'JavdbLogin': ('lib.login', 'JavdbLogin'),
    'AutoLogin': ('lib.auto_login', 'AutoLogin'),
    'Platform': ('lib.platform', 'Platform'),
    'add_platform_prefix': ('lib.platform', 'add_platform_prefix'),
    'get_platform_by_name': ('lib.platform', 'get_platform_by_name'),
    'remove_platform_prefix': ('lib.platform', 'remove_platform_prefix'),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        module_name, attr_name = _LAZY_EXPORTS[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'lib' has no attribute {name!r}")
