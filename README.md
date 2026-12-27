# Warehouse Sync

一个纯 Python 标准库实现的仓库零部件同步服务。服务提供手机和电脑浏览器共用的响应式 Web 界面、SQLite 本地数据、版本校验、审计日志、幂等库存变更以及外部数据库记录差异预览 API。

## v2 启动

在 `G:\warehouse-sync` 目录执行：

```powershell
python .\server.py
```

v2 默认监听 `0.0.0.0:8765`，启动时会打印：

- `http://localhost:8765/`
- `http://127.0.0.1:8765/`
- 检测到的每个本机 LAN IPv4 地址，例如 `http://192.168.1.20:8765/`

也可以指定端口、监听地址和 SQLite 文件：

```powershell
python .\server.py --host 0.0.0.0 --port 8765 --db .\warehouse.db
```

## 手机通过同一 Wi-Fi 访问

1. 让电脑和手机连接同一个 Wi-Fi。
2. 在电脑启动服务，找到控制台输出中的 LAN IPv4 URL。
3. 在手机浏览器输入该 URL，例如 `http://192.168.1.20:8765/`。
4. 如果页面无法打开，检查 Windows 防火墙是否允许 Python 通过 8765 端口，并确认电脑网络没有设置为阻止局域网访问。

前端每 2 秒调用 `GET /api/sync?since_version=版本号` 检查增量变更。一个设备保存库存后，其他已打开的设备通常会在下一次轮询后刷新页面数据。

## 验收和测试

```powershell
python -m py_compile .\server.py .\tests\test_app.py
python -m unittest discover -s tests -v
```

## 主要 API

- `GET /api/health` 返回服务状态和当前数据版本
- `GET /api/summary` 获取库存概览和全局版本
- `GET /api/parts` 查询零部件
- `POST /api/parts`、`PUT /api/parts/{id}`、`DELETE /api/parts/{id}` 管理零部件
- `POST /api/parts/{id}/movements` 登记入库、出库或损耗。可带 `request_id` 保证重复提交幂等
- `GET /api/sync?since_version=0` 拉取指定版本之后的审计变更，前端短轮询使用此接口
- `POST /api/sync` 批量提交操作并返回应用结果、冲突和增量变更
- `POST /api/compare` 传入本地数据库导出的 JSON 记录进行差异预览。此版本只读对比，不会覆盖数据

默认数据库是服务目录下的 `warehouse.db`。`--db` 或 `WAREHOUSE_DB` 可以指定其他 SQLite 文件。
