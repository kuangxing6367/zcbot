"""插件开发辅助（公开子包）。

``framework.plugin_dev.harness`` 提供不依赖 pytest 的插件自检能力：
``PluginHarness`` 在隔离环境里加载插件并记录它对 ctx 的登记调用，
``check_plugin`` 返回机器可读的自检结果。
"""
