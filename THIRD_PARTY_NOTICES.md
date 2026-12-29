# THIRD_PARTY_NOTICES

本项目 v5.0.0 参考以下开源项目的产品设计思路，代码由本项目独立编写，未复制其源码、页面、图标或文案。

- InvenTree，MIT License，https://github.com/inventree/InvenTree
- openstock，MIT License，https://github.com/TMBeaver/openstock
- GreaterWMS，Apache License 2.0，https://github.com/GreaterWMS/GreaterWMS

本项目运行时只使用 Python 标准库和 SQLite，没有新增第三方运行时依赖。

## v5.7.0 设计参考

- InvenTree（MIT License）仅借鉴批次、效期跟踪与先到期先出（FEFO）的思路，未复制代码。
- GreaterWMS（Apache License 2.0）仅借鉴效期分级预警看板的思路，未复制代码。

## v5.8.0 设计参考

- InvenTree（MIT License）仅借鉴库位、批次与序列号追溯的概念，未复制代码。
- GreaterWMS（Apache License 2.0）仅借鉴库位容量与利用率管理的概念，未复制代码。
- 本版本沿用 Python 标准库、SQLite 与原有前端结构，没有新增第三方运行时依赖。

## v5.9.0 设计参考

- InvenTree（MIT License）仅借鉴呆滞库存与库存流转分析的概念，未复制代码。
- GreaterWMS（Apache License 2.0）仅借鉴超储与周转看板的概念，未复制代码。
- 本版本沿用原有依赖，没有新增第三方运行时依赖。

## v5.10.0 设计参考

- InvenTree（MIT License）仅借鉴库龄、库存持有与借出管理的概念，未复制代码。
- GreaterWMS（Apache License 2.0）仅借鉴库龄与资金占用看板的概念，未复制代码。
- 本版本没有新增第三方运行时依赖。

## v5.11.0 设计参考

- InvenTree（MIT License）仅借鉴库存盘点快照与库存估值的概念，代码独立实现，未复制源码。
- GreaterWMS（Apache License 2.0）仅借鉴盘点差异与减值看板的概念，代码独立实现，未复制源码。
- 保留全部既有声明；本版本仍仅使用原有 Python 标准库、SQLite 和原生前端，无新增第三方运行时依赖。

## v5.12.0 设计参考

- 沿用已有 InvenTree 的补货、安全库存和库位库存设计概念，以及 GreaterWMS 的仓间调拨建议思路；本版算法、后端、前端和测试均独立实现，未复制第三方源码。
- 保留全部既有记录；运行时仍仅使用 Python 标准库、SQLite 和原生前端，没有新增第三方运行时依赖。

## v5.13.0 实现说明

- 延续既有 InvenTree 和 GreaterWMS 的仓储管理设计参考记录。需求预测使用简单指数平滑和一步回测，循环盘点复用本项目已有的 ABC 分级。代码、页面和测试均独立实现，未复制第三方源码或资源。
- 本版继续使用 Python 标准库、SQLite 和原生前端。Node.js 仅用于运行已有模式的前端回归夹具，无新增运行时依赖。

## v5.14.0 实现说明

- 缺货风险复用本项目自身需求预测的简单指数平滑，供应商绩效为按供应商分组的只读聚合，均未复制第三方源码。延续 InvenTree（MIT）补货/安全库存概念与 GreaterWMS（Apache-2.0）报表面板布局思路的既有参考记录，仅借鉴思路，代码、页面与测试独立实现。
- 保留全部既有声明；运行时仍仅使用 Python 标准库、SQLite 与原生前端，无新增第三方运行时依赖。
