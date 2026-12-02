# 流式上传与重试的请求体可重放边界

**交付判据（原样保留）**：文件流和生成器和bytes请求体在重试及重定向时的可重放性不同，分析PreparedRequest与urllib3重试责任并用。

- 分析仓库：`/srv/fb2/morning2011/0047-requests-2-6529605e`（requests 源码树，版本 `2.34.2`，见 `src/requests/__version__.py`）
- 依赖实现：urllib3 `2.0.7`（`/usr/lib/python3/dist-packages/urllib3/`），Python `3.12.3`，Linux
- 分析方式：精读 requests 与 urllib3 调用链源码 + 本地 loopback  raw-socket 服务器实证（不依赖外部网络、不使用容器）
- 日期：2026-12-02

---

## 0. 结论速览

请求体在 `PreparedRequest.body` 中以三种**本质不同的对象形态**存在，而"重放"发生在两个相互独立、嵌套但不共享状态的层次上：

| 请求体输入 | `PreparedRequest.body` 定型为 | 分帧 | `_body_position` | urllib3 层重试时 | requests 层 307/308 重定向时 |
|---|---|---|---|---|---|
| `bytes` / `str` / `json=` / 表单 / `files=`（multipart 预读） | 不可变 `bytes`（`models.py:652`） | `Content-Length` | `None`（`models.py:602-603` 把 bytes/str 排除出流式分支） | **完整重发**（`body_to_chunks` 每次新包一个 tuple，`util/request.py:215-217`） | **完整重发**（copy 共享不可变 bytes，`models.py:462`） |
| 文件流 `data=open(f,'rb')`、`io.BytesIO` 等带 `read/tell/seek` 的对象 | **原文件对象引用**，不缓冲全文（`models.py:609`） | 能算长度则 `Content-Length`（`utils.py:160-228`），否则 `Transfer-Encoding: chunked`（`models.py:627-630`） | 记录 prepare 时的 `tell()` 偏移（`models.py:611-616`） | **完整重发**——靠 **urllib3 自己的** `body_pos` 回卷（`connectionpool.py:765`、`util/request.py:134-181`） | **完整重发**——靠 **requests 的** `rewind_body()` 回卷（`sessions.py:278-284`、`utils.py:1139-1155`） |
| 生成器 / 无长度迭代器 `data=gen()` | **原生成器对象**（一次性） | 必然 `Transfer-Encoding: chunked`（`super_len` 取不到长度，`models.py:604-607,629-630`） | `None`（生成器没有 `tell`，`models.py:611` 守卫不通过） | **第 2 次起静默发送空 chunked 体**（生成器已耗尽；`connection.py:398-414` 只发出终止块 `0\r\n\r\n`） | 307/308 保体重定向时，目标跳收到**空体**，客户端仍得到 200——静默数据丢失（实测见 §4） |
| 带 `tell` 但无 `seek`（或 `tell()` 抛 OSError）的类文件对象 | 原对象 | chunked | `0` 或哨兵 `object()`（`models.py:616-620`） | urllib3 回卷失败抛 `UnrewindableBodyError`/`ValueError`（`util/request.py:165-181`） | requests 在发下一靠前抛 `UnrewindableBodyError`（`utils.py:1143-1155`；实测复现） |
| 301/302/303 重定向（任何 body） | requests 直接 `body=None` 并清除三个分帧头、方法改 GET（`sessions.py:247-258,370-392`） | — | — | 不适用（requests 设 `redirect=False`，urllib3 原生重定向循环在本链路休眠，`adapters.py:701`） | 体被策略性丢弃，不存在重放问题 |

**责任划分一句话**：`PreparedRequest` 是请求的完整状态载体与 requests 侧 HTTP 语义策略（方法改写、头清洗、auth/cookie/proxy 重建、重定向回卷）的落点；`HTTPAdapter` 把 `request.body` 原样交给 urllib3，并把 `self.max_retries`（一个 `urllib3.util.Retry`）作为**传输层重试策略**注入；urllib3 在**同一次** `urlopen` 调用内执行重试递归并自行负责文件体位置回卷。requests 的重定向循环在**另一个层次**上逐跳重新调用 `adapter.send`，并用 `PreparedRequest._body_position` 做自己的回卷。两套回卷快照互不知道对方的存在（adapter 调用 `urlopen` 时不传 `body_pos`，`adapters.py:696-708`），只是对"可 seek 文件"恰好记录了同一个起始偏移。

---

## 1. 三类请求体在 `PreparedRequest` 中的定型

### 1.1 分类判定：`prepare_body` 的分叉

入口是 `PreparedRequest.prepare()`，其固定顺序为 method → url → headers → cookies → **body** → auth → hooks（`src/requests/models.py:424-451`，`prepare_body` 调用在 `models.py:444`）。

`prepare_body`（`src/requests/models.py:576-652`）的第一道判据是"是否为流式可迭代体"：

```python
# models.py:602-603
is_iterable = isinstance(data, Iterable) or hasattr(data, "__iter__")
if is_iterable and not isinstance(data, (str, bytes, list, tuple, Mapping)):
    ...
    body = data                                   # models.py:609  保留原对象
    if getattr(body, "tell", None) is not None:   # models.py:611
        self._body_position = body.tell()         # models.py:616  记录起始偏移
        ...
    if length:
        self.headers["Content-Length"] = ...     # models.py:628
    else:
        self.headers["Transfer-Encoding"] = "chunked"  # models.py:630
```

要点：

1. **文件对象与生成器走同一个"流式分支"**，因为 `io.IOBase` 本身实现了 `__iter__`（按行迭代），而生成器也是 `Iterable`。二者的区分不在 requests 的分类逻辑里，而在对象是否提供 `tell/seek`（位置状态）以及是否可重复迭代。
2. `bytes`、`str`、`list`、`tuple`、`Mapping`（dict）被显式排除出流式分支（`models.py:603`），进入 `else`（`models.py:631-650`）：
   - `files=` 非空时走 `_encode_files`（`models.py:636-637`）；
   - 否则 `_encode_params`（`models.py:640`）。`_encode_params` 对 `str/bytes` 原样返回、对 `has_read` 对象原样返回、对 Mapping/序列做 `urlencode`（`models.py:161-180`）；
   - 最后 `prepare_content_length(body)` 统一写 `Content-Length`（`models.py:646,654-668`）。
3. `json=` 在 `prepare_body` 开头被序列化为 **UTF-8 bytes**（`models.py:588-599`）。
4. 流式体与 `files=` 互斥，同时给出 `NotImplementedError("Streamed bodies and files are mutually exclusive.")`（`models.py:622-625`）。

### 1.2 bytes 系：物化的不可变值

- `data=b"...""`：`body` 就是该 bytes，`prepare_content_length` 经 `super_len`（`utils.py:169-170` 的 `__len__` 分支）写入 `Content-Length`。
- `data="..."`：`_encode_params` 原样返回 str（`models.py:161-162`）；注意 `super_len` 在 urllib3 2.x 下会先把 str 按 UTF-8 编码再取长度（`src/requests/utils.py:164-167`），与 urllib3 2.x 把 str 体按 UTF-8 处理一致。
- `json=`、表单 dict、`list[tuple]`：全部在 prepare 阶段物化为 bytes/str。
- **`files=` 多部分上传是"伪装成文件上传的 bytes 体"**：`_encode_files` 对每个文件对象立即 `fp.read()` 读入内存（`models.py:238-239`），再由 `urllib3.filepost.encode_multipart_formdata` 拼成完整 bytes（`models.py:249`）。用户文件流在 **prepare 阶段就被一次性消费完**，之后 `PreparedRequest.body` 是完整 multipart bytes，对重试/重定向完全可重放，代价是整包驻留内存。

### 1.3 文件流：带位置状态的活对象 + 起始偏移快照

对 `data=open("massive-body","rb")`（官方推荐用法，`docs/user/advanced.rst:349-363`）或 `io.BytesIO`：

- `super_len`（`src/requests/utils.py:160-228`）决定 `Content-Length`：
  - 有 `__len__` 用 `len`（`utils.py:169-170`）；
  - 真实文件有 `fileno`，用 `os.fstat(fileno).st_size`（`utils.py:175-184`）；文本模式还会发 `FileModeWarning`（`utils.py:188-199`）；
  - `BytesIO/StringIO` 没有可用 `fileno`，则 `seek(0,2)` 到尾取长度再 `seek` 回**调用时位置**（`utils.py:212-221`），因此部分读过的对象也能得到"剩余字节数"；
  - 返回值是 `max(0, total_length - current_position)`（`utils.py:228`）——即 `Content-Length` 描述的是**从当前偏移到 EOF 的剩余长度**。
- 随后 `prepare_body` 再调一次 `body.tell()`，把**同一个起始偏移**存入 `PreparedRequest._body_position`（`models.py:611-616`；字段声明在 `models.py:405`，初始化在 `models.py:421-422`）。若 `tell()` 抛 `OSError`（如 stdin 这类特殊 fd），则存入哨兵 `object()` 而非 `None`（`models.py:617-620`），注释说明这是为了让后续重定向"宁可抛 `UnrewindableBodyError`，也不要挂死连接"（对应使用点注释 `sessions.py:275-277`）。

因此文件流的可重放性**不是对象的固有属性，而是依赖 `seek/tell` 位置协议**：发送会推进文件偏移，重放必须把偏移拨回 `_body_position`。

### 1.4 生成器/迭代器：一次性、无位置、只能 chunked

`data=gen()`（官方 chunked 上传示例，`docs/user/advanced.rst:371-379`）进入同一流式分支，但：

- `super_len(generator)` 取不到 `__len__/len/fileno`，`tell` 也不存在，最终长度归 0（`utils.py:225-226`），`length` 为假 → 设置 `Transfer-Encoding: chunked`（`models.py:629-630`）；
- `getattr(body, "tell", None)` 为 `None` → **`_body_position` 保持 `None`**（`models.py:611` 不进入）；
- `body` 就是那个生成器实例本身。生成器的迭代协议是一次性的：`iter(gen) is gen`，耗尽后再迭代得到空序列。

> 精细边界：真正不可重放的是"**一次性迭代器对象**"。若传入的是一个自定义**可重复迭代对象**（`__iter__` 每次返回新生成器），则两层在每次发送时都重新 `iter(body)`（urllib3 侧 `util/request.py:244`），它天然可重放，且不需要 `seek`。判据的关键是"每次消费是否产生新的数据源"，而非类型名字。

### 1.5 `PreparedRequest.copy()` 是浅拷贝：body 共享同一引用

重定向每一跳都从 `req.copy()` 复制 PreparedRequest（`sessions.py:205`），而 `copy()` 对 body 与位置标记是**引用共享**：

```python
# models.py:456-465
p.body = self.body              # models.py:462  同一个 body 对象
p._body_position = self._body_position  # models.py:464
```

这意味着：重定向回卷 `seek` 的是所有跳共享的那个文件对象；对 bytes 无影响（不可变）；对生成器则意味着上一跳耗尽的状态会被下一跳直接继承。

---

## 2. 对象与状态沿调用链的变化

### 2.1 首次发送主链

```
Session.request(...)                         sessions.py:557-653
  ├─ Request(method,url,data=body,...)       sessions.py:623-634
  ├─ self.prepare_request(req)              sessions.py:635  → Session.prepare_request (sessions.py:511)
  │     └─ Request.prepare()                 models.py:360-376
  │           └─ PreparedRequest.prepare()    models.py:424-451
  │                 └─ prepare_body()         models.py:576-652  ← 三种形态在此定型（见 §1）
  └─ self.send(prep, timeout=, allow_redirects=, stream=, verify=, cert=, proxies=)
                                               sessions.py:646-651
       Session.send()                          sessions.py:752-829
         ├─ adapter = self.get_adapter(url)    sessions.py:778  （http:///https:// 挂的是 HTTPAdapter）
         ├─ r = adapter.send(request, **kw)    sessions.py:784
         │     HTTPAdapter.send()              adapters.py:634-748
         │       ├─ conn = get_connection_with_tls_context(...)  adapters.py:662-664
         │       ├─ self.add_headers(...)      adapters.py:670-677
         │       ├─ chunked = not(body is None or "Content-Length" in headers)
         │       │                                          adapters.py:679
         │       └─ conn.urlopen(
         │              method=, url=,
         │              body=request.body,     adapters.py:699  ← 原对象直通，无拷贝、无回卷
         │              headers=request.headers,
         │              redirect=False,        adapters.py:701  ← 重定向交给 requests
         │              preload_content=False, adapters.py:703
         │              retries=self.max_retries, adapters.py:705 ← Retry 策略注入点
         │              chunked=chunked)       adapters.py:707
         │             ConnectionPool.urlopen()  connectionpool.py:596-976
         │               ├─ retries = Retry.from_int(retries, ...)  connectionpool.py:715-716
         │               ├─ body_pos = set_file_position(body, body_pos)  cp.py:765
         │               ├─ conn = self._get_conn(...)             cp.py:770
         │               └─ self._make_request(conn,...,body=body,...) cp.py:791-804
         │                     └─ conn.request(...)  (urllib3 覆盖 http.client)
         │                           connection.py:319-414
         │                           ├─ chunks,_ = body_to_chunks(body, method, blocksize=16384)
         │                           │                     connection.py:363；request.py:189-256
         │                           ├─ 分帧决策（CL / TE:chunked） connection.py:367-388
         │                           ├─ endheaders()              connection.py:395
         │                           └─ for chunk in chunks: self.send(...)
         │                                             connection.py:398-409
         │                              chunked 时补发 b"0\r\n\r\n" connection.py:413-414
         ├─ 响应钩子 dispatch_hook("response",...)  sessions.py:791
         ├─ extract_cookies_to_jar(...)            sessions.py:799
         ├─ if allow_redirects: 排空 resolve_redirects 生成器  sessions.py:802-805
         └─ if not stream: r.content               sessions.py:826-827
       HTTPAdapter.build_response()               adapters.py:365-401
         └─ response.request = req; response.connection = self  adapters.py:398-399
```

**状态随发送的变化**：

- bytes 体：`body_to_chunks` 走 `isinstance(body,(str,bytes))` 分支，返回 `(to_bytes(body),)`（`util/request.py:215-217`）。每次 `conn.request` 都从同一 bytes 重新构造一个单元素 tuple，源对象状态不变。
- 文件体：走 `hasattr(body,"read")` 分支，`chunk_readable()` 是一个闭包生成器，每次 `conn.request` 新建，但底层读的是**同一个文件对象**，按 `blocksize=16384`（`connection.py:140`）循环 `body.read(blocksize)` 直到 `b""`（`util/request.py:220-233`）。发送完成后文件偏移停在 EOF；这就是重放前必须 `seek` 的原因。
- 生成器体：走鸭子类型分支 `chunks = iter(body)`（`util/request.py:237-245`）。首次发送耗尽生成器；之后同一对象的 `iter()` 返回自身且为空。
- `chunked` 标志的来源有两层：requests 已为无长度流写入 `Transfer-Encoding: chunked` 头（`models.py:630`），adapter 又据"有无 Content-Length"算出 `chunked=True`（`adapters.py:679`）；urllib3 在 `connection.request` 中对显式 `chunked=True` 直接按块分帧（`connection.py:368-370,406-407`），并在迭代结束后无条件发送终止块（`connection.py:413-414`）。**因此耗尽的生成器在重试时不会报错，而是被合法地编码成一个零长 chunked 请求。**

### 2.2 路径 A 的状态机：urllib3 重试环（同一次 `urlopen` 内递归）

`ConnectionPool.urlopen` 是一个**递归重试状态机**，所有重试都复用入参的同一个 `body` 与跨递归携带的 `body_pos`：

1. 入口 `body_pos = set_file_position(body, body_pos)`（`connectionpool.py:765`）。首次调用 `body_pos=None`：若 body 有 `tell`，记录 `body.tell()`；`tell()` 抛 OSError 则记为 `_FAILEDTELL` 哨兵（`util/request.py:134-151`，哨兵定义 `util/request.py:39-45`）。
2. 调用 `_make_request` 真正发请求（`connectionpool.py:791-804`）。
3. **异常路径**（连接/读取/TLS 等）：异常被归一化为 `ProtocolError("Connection aborted.", ...)` 等（`connectionpool.py:815-843`），调用 `retries.increment(method, url, error=new_e, ...)`（`connectionpool.py:845-847`）；`Retry.increment` 按错误类别扣减 `connect/read/other` 计数（`retry.py:462-479`），耗尽时抛 `MaxRetryError`（`retry.py:515-517`），否则返回**新的** Retry 对象（`retry.py:505-513`）；随后 `retries.sleep()`（`connectionpool.py:848`，受 `backoff_factor`/`Retry-After` 控制）。`finally` 中关闭并丢弃坏连接（`connectionpool.py:853-868`），`if not conn:` 递归 `self.urlopen(..., body, ..., retries, ..., body_pos=body_pos, ...)`（`connectionpool.py:870-891`，回卷位置在 `cp.py:887`）。
4. **状态码路径**：收到响应后，若 `retries.is_retry(method, status, has_retry_after)` 为真（`status_forcelist` 命中或带 `Retry-After` 的 413/429/503，`retry.py:385-405,187`），`increment(response=...)` 扣 `status` 计数（`retry.py:491-499`），`response.drain_conn()` 后递归（`connectionpool.py:944-974`，`body_pos` 传递在 `cp.py:970`）。
5. 递归入口再次执行 `set_file_position(body, body_pos)`：此时 `body_pos` 是整数 → 调 `rewind_body(body, pos)` → `body.seek(pos)`（`util/request.py:141-142,154-181`）。**这就是 urllib3 层面对文件体的重放边界**；bytes 不需要它（值本身可重复取）；无 `tell` 的生成器 `body_pos` 始终为 `None`，什么都不做。
6. urllib3 自己也有重定向递归（303 改 GET 并 `body=None`、跨域剥头，`connectionpool.py:894-942`），但 requests 固定传 `redirect=False`（`adapters.py:701`），所以这一分支在 requests 链路中**不会触发**——重定向职责全部上移到 requests。

重试策略的默认形态值得注意：`HTTPAdapter.__init__` 在 `max_retries=0`（`DEFAULT_RETRIES = 0`，`adapters.py:81`）时构造 `Retry(0, read=False)`（`adapters.py:208-209`），否则 `Retry.from_int(max_retries)`（`adapters.py:211`；传入 `Retry` 实例时原样返回，`retry.py:279-280`）。适配器文档明确默认不重试（`adapters.py:168-174`；文档 `docs/user/advanced.rst:1035-1051` 给出挂载 `Retry` 的范式，且示例显式 `allowed_methods={'POST'}`，因为 urllib3 2.x 的 `DEFAULT_ALLOWED_METHODS` 只含 `HEAD/GET/PUT/DELETE/OPTIONS/TRACE`，**不含 POST/PATCH**，`retry.py:182-184,377-383`）。

### 2.3 路径 B 的状态机：requests 重定向环（`resolve_redirects` 生成器）

顶层 `Session.send` 在 `allow_redirects=True` 时创建生成器并排空：`gen = self.resolve_redirects(r, request, **kwargs); history = [resp for resp in gen]`（`sessions.py:802-805`）。每次循环（`sessions.py:204-307`）：

1. `prepared_request = req.copy()`（`sessions.py:205`）——浅拷贝，body 与 `_body_position` 共享（§1.5）。
2. 把当前响应记入 history（`sessions.py:208-209`），消费响应体以释放 socket：`resp.content`，失败则 `resp.raw.read(...)`（`sessions.py:211-214`）；超过 `max_redirects`（默认 `DEFAULT_REDIRECT_LIMIT = 30`，`models.py:103`；检查在 `sessions.py:216-219`）抛 `TooManyRedirects`；`resp.close()`（`sessions.py:222`）。
3. 解析/拼接 Location（含协议相对 URL、fragment 继承、`urljoin`，`sessions.py:224-243`），写回 `prepared_request.url`（`sessions.py:245`）。
4. `rebuild_method`（`sessions.py:247` → `370-392`）：303（非 HEAD）→ GET；302（非 HEAD）→ GET（浏览器兼容）；301 且原方法为 POST → GET。
5. **方法/体策略分流**（`sessions.py:249-258`，对应 issue #1084/#3490）：
   - 状态码**不是** 307/308（即 301/302/303 及其他）：弹出 `Content-Length/Content-Type/Transfer-Encoding`，并 `prepared_request.body = None`（`sessions.py:255-258`）。体被丢弃，下一跳是无体请求。
   - 307/308（`codes.temporary_redirect/permanent_redirect`）：保留方法与 body，进入回卷判定。
6. 剥 `Cookie` 头后从响应与 jar 重新抽取/合并 cookie 并 `prepare_cookies`（`sessions.py:260-269`）；`rebuild_proxies`（`sessions.py:272` → `334-368`）与 `rebuild_auth`（`sessions.py:273` → `309-332`：跨 host 按 `should_strip_auth` 剥 `Authorization`，`sessions.py:154-184`；必要时用 netrc 重新认证）。
7. **回卷判据与动作**（`sessions.py:275-284`）：

   ```python
   rewindable = prepared_request._body_position is not None and (
       "Content-Length" in headers or "Transfer-Encoding" in headers)
   if rewindable:
       rewind_body(prepared_request)
   ```

   `rewind_body`（`src/requests/utils.py:1139-1155`）要求 body 有 `seek` 且 `_body_position` 是整数，否则抛 `UnrewindableBodyError`（`exceptions.py:146-147`）；`seek` 抛 OSError 也包装成该异常。
8. `req = prepared_request`（`sessions.py:287`），然后以 **`allow_redirects=False`** 递归调用 `self.send(req, ...)`（`sessions.py:292-301`）——这是一次全新的 `Session.send → adapter.send → conn.urlopen` 生命周期：重新选 adapter/连接、**重新获得该 adapter 配置的完整 urllib3 重试预算**（`self.max_retries` 模板不变，但每个 `urlopen` 内的计数链独立），但不再由嵌套 send 处理重定向；外层生成器从响应取新的 Location 进入下一轮（`sessions.py:303-307`）。
9. `Session.send` 末尾把各跳响应整理成 `r.history`（`sessions.py:810-815`）。当 `allow_redirects=False` 时，还会用 `yield_requests=True` 再跑一次 `resolve_redirects` 取第一个 PreparedRequest 存为 `r._next`（`sessions.py:818-824`；生成器在 `yield req` 处返回，`sessions.py:289-290`），供 `Response.next()` 使用——这条预检路径同样会执行 §2.3 第 4-7 步的拷贝与回卷准备，但不发送。

### 2.4 旁支：Digest 401 挑战构成第三条重放路径

`HTTPDigestAuth.__call__` 在 prepare 认证阶段保存 `self._thread_local.pos = r.body.tell()`（无 `tell` 则置 `None`，`src/requests/auth.py:331-338`），并注册 `response` 钩子 `handle_401`（`auth.py:339-340`）。收到 401 且带 digest 质询时，`handle_401` 先用保存的位置 `seek` 回文件体（`auth.py:286-290`），消费并关闭原响应（`auth.py:300-301`），`prep = r.request.copy()`（`auth.py:302`），加 Authorization 后通过 **`r.connection.send(prep, **kwargs)`** 重发（`auth.py:312`；`r.connection` 即 `build_response` 挂上的 adapter，`adapters.py:399`）。这是 requests 层独立于重定向循环的又一次"请求体重放"，同样**只对可 seek 文件有效，对生成器无效**（`pos=None` 时不回卷，耗尽的生成器被原样重发）。本报告判据聚焦重试与重定向，此路径列出以完备调用图。

---

## 3. 两条处理路径的语义与代价比较

### 3.1 路径 A：urllib3 传输层重试（`adapter.send` 内的递归）

- **触发与决策**：由 `Retry` 策略决定（连接错误 / 读错误 / 状态码 / 重定向 / other 五类计数，`retry.py:200-237,426-521`）；requests 默认关闭（`Retry(0, read=False)`，`adapters.py:208-209`），需用户显式挂载 `HTTPAdapter(max_retries=Retry(...))`（测试范式见 `tests/test_requests.py:2740-2747`）。
- **对象语义**：不复制 `PreparedRequest`，同一 `request.body` 引用贯穿所有尝试；重试对 requests 的钩子/cookie/历史不可见（响应钩子只在最终响应返回后执行一次，`sessions.py:791`）。
- **回卷责任**：urllib3 自管 `body_pos` 快照与 `seek`（`connectionpool.py:765,887,970`；`util/request.py:134-181`）。requests 的 `_body_position`/`rewind_body` 在这条路径上**完全不被调用**。
- **失败语义**：重试可能发生在"请求已到达服务器"之后（读超时、`status_forcelist` 的 5xx），因此非幂等方法有重复处理风险——urllib3 用 `allowed_methods` 默认白名单（不含 POST）缓解，但用户显式放开（如文档示例 `allowed_methods={'POST'}`）后，重放正确性就落到 body 的可重放性上。
- **代价**：
  - bytes：零额外 I/O 准备，每次重发仅重复线上字节；内存常驻 O(body)。
  - 可 seek 文件：每次重试一次 `seek` 系统调用 + 从偏移 0（快照点）重新 `read` 并重传；若上次已发送 N 字节后断连，**不会断点续传**，前缀重传；内存占用仍为块级 O(16KB)。
  - 生成器：无回卷能力；代价表现为**正确性代价**——静默空体（或若生成器背后是游标/网络流，还可能产生副作用与资源状态不一致）。
  - 连接代价：异常路径丢弃坏连接并重新 `_get_conn`/建连（`connectionpool.py:853-868`）；状态码路径 `drain_conn()` 后尽量复用池连接。

### 3.2 路径 B：requests HTTP 语义重定向（`resolve_redirects` 生成器）

- **触发与决策**：服务器返回 301/302/303/307/308 且 `allow_redirects=True`（默认）；策略由 requests 实现（方法改写、体丢弃、头清洗、auth/cookie/proxy 重建、跨域凭证保护、`max_redirects=30`）。
- **对象语义**：每跳 `req.copy()` 产生新的 PreparedRequest（头/cookie jar 复制，body **浅共享**，`models.py:456-465`）；每跳是一次完整的 `Session.send → adapter.send`，经过响应钩子之外的全部准备（cookie、auth），但嵌套调用固定 `allow_redirects=False` 以防递归。
- **回卷责任**：requests 用自己的 `_body_position` 快照 + `rewind_body`（`sessions.py:278-284`），判据比 urllib3 多一个条件——**必须存在分帧头**（CL 或 TE），这是因为没有任何分帧信息的体在 HTTP 上本就无法可靠重放；回卷失败显式抛 `UnrewindableBodyError`。
- **预算与状态**：每跳各自走一次 `conn.urlopen`，因此**每跳拥有独立完整的 urllib3 重试计数链**（同一 `Retry` 模板对象被 `increment` 派生为新对象，不被修改，`retry.py:42-43` 注释明确"each retry attempt will create a new Retry object"）。
- **代价**：
  - 每跳额外成本：响应体消费/连接释放（`sessions.py:212-222`）、URL 解析、cookie 抽取与重编码、可能的 auth 重建（netrc/OAuth 式 `prepare_auth` 会 `__dict__.update`，`models.py:691-697`）、可能的 TLS 建连；
  - 301/302/303：body 直接置 None，文件/生成器是否耗尽都不再重要（但原对象的首次读取已经发生）；
  - 307/308 + 可 seek 文件：一次 `seek` + 整体重新上传到新 URL（跨 host 时还可能经历代理/TLS）；
  - 307/308 + 生成器：不回卷，目标跳静默发空 chunked 体；
  - 307/308 + 不可回卷对象：在发出下一靠前快速失败（`UnrewindableBodyError`），避免把错误体发到重定向目标。

### 3.3 两条路径对照

| 维度 | 路径 A：urllib3 重试 | 路径 B：requests 重定向 |
|---|---|---|
| 所在层次 | 传输/连接池层（`urllib3.connectionpool`） | HTTP 语义/会话层（`requests.sessions`） |
| 入口 | `HTTPAdapter.send → conn.urlopen(retries=self.max_retries)`（`adapters.py:696-708`） | `Session.send → resolve_redirects`（`sessions.py:802-805,186-307`） |
| 触发条件 | `Retry` 计数与分类（错误或 `status_forcelist`/Retry-After） | 3xx + `Location`，`allow_redirects=True` |
| PreparedRequest | 同一对象贯穿，不复制 | 每跳 `copy()`，body 浅共享（`models.py:462`） |
| 谁决定重发策略 | urllib3 `Retry`（默认关闭：`Retry(0, read=False)`） | requests 重定向策略（默认开启，上限 30 跳） |
| body 回卷机制 | urllib3 `body_pos` + `set_file_position/rewind_body`（`util/request.py:134-181`） | requests `_body_position` + `utils.rewind_body`（`utils.py:1139-1155`） |
| 回卷快照时机 | 每次 `urlopen` 入口对当前 `tell()` 自动记录；递归时回卷 | `prepare_body` 时记录一次；每跳发送前按判据回卷 |
| 对 bytes | 天然可重放 | 天然可重放 |
| 对可 seek 文件 | 可重放（seek 到 urllib3 记录点） | 可重放（seek 到 `_body_position`） |
| 对一次性生成器 | 不可重放：重试发空 chunked 体 | 307/308 不可重放：目标跳发空体；301/302/303 则丢体改 GET |
| 失败可见性 | 重试耗尽抛 `MaxRetryError`，adapter 翻译为 requests 异常（`adapters.py:713-729`）；回卷失败抛 urllib3 `UnrewindableBodyError` | 回卷失败抛 requests `UnrewindableBodyError`（`exceptions.py:146`）；重定向超限抛 `TooManyRedirects` |
| 钩子/cookie/auth | 重试对 requests 不可见 | 每跳重建 cookie/auth/proxy，剥跨域凭证 |
| 重试预算 | 一次 `urlopen` 内跨尝试递减 | 每个重定向跳一次新的 `urlopen`，预算按跳重置 |
| 主要额外代价 | 重传字节 + 可能重建连接 | 整跳请求生命周期 + 语义重建 + 整体重传 |

**并用关系**：requests 不自己实现传输重试，而是把 `Retry` 交给 urllib3；urllib3 不处理 HTTP 重定向（被 `redirect=False` 关闭），而是把 3xx 响应交回 requests。二者通过 `HTTPAdapter.send` 这一接缝串联：PreparedRequest 既是 requests 的状态载体，也是 adapter 向 urllib3 传递 `body/headers/method` 的数据契约。两套回卷机制是这一责任划分下的**平行兜底**，而非协同协议。

---

## 4. 可重放矩阵的运行时实证

为验证上述源码推断，在本机用 Python 3.12 直接加载工作区 `src/requests`（2.34.2）与系统 urllib3 2.0.7，起一个线程化 raw-socket HTTP 服务器（自行解析 `Content-Length` 与 chunked 请求体并逐跳记录服务端实际收到的字节），分别驱动两条路径。探针为一次性 stdin 脚本，未修改仓库任何文件。

### 4.1 路径 A 实证：urllib3 状态码重试

挂载 `HTTPAdapter(max_retries=Retry(total=2, status_forcelist=[503], allowed_methods=None, respect_retry_after_header=False))`；服务器对 `/retry/<tag>` 前两次返回 `503`、第三次返回 `200`（即客户端共 3 次尝试），每次完整读取并记录请求体。

| body 输入 | 分帧 | 第 1 次服务端收到 | 第 2 次 | 第 3 次 | 客户端结果 |
|---|---|---|---|---|---|
| `b"BYTES-BODY-PAYLOAD-0123456789"`（29B） | CL=29 | 完整 29B | 完整 29B | 完整 29B | `HTTP 200` |
| 真实临时文件（140B，`open(...,"rb")`） | CL=140 | 完整 140B | 完整 140B | 完整 140B | `HTTP 200` |
| `io.BytesIO`（31B） | CL=31 | 完整 31B | 完整 31B | 完整 31B | `HTTP 200` |
| 生成器 `yield b"GEN-PART-1-"; yield b"GEN-PART-2-END"` | chunked | `b'GEN-PART-1-GEN-PART-2-END'` | `b''` | `b''` | `HTTP 200`（**服务端后两次收到空体，客户端无异常**） |

生成器两次重试时服务端记录的原始请求头为 `Transfer-Encoding: chunked`、无 `Content-Length`，体解析结果为空——对应 `connection.py:398-414` 对耗尽迭代器只发出终止块。文件体在重试中三次完整，回卷只可能来自 urllib3 的 `body_pos`（requests 重试路径不调用 `rewind_body`，见 §2.2/§3.1）。

### 4.2 路径 B 实证：requests 重定向

使用默认 `Session()`（默认 adapter 即 `Retry(0, read=False)`，本次无传输重试变量），`POST` 到返回 `307` 并 Location 到 `/target/<tag>` 的端点；服务器分别记录首跳与目标跳。

| body 输入 | 首跳 `/r307/<tag>` | 目标跳 `/target/<tag>` | 客户端结果 |
|---|---|---|---|
| bytes（30B） | POST CL=30，完整 | POST CL=30，完整 | 最终 `200`，URL 为 `/target/bytes` |
| 真实文件（142B） | POST CL=142，完整 | POST CL=142，完整 | 最终 `200` |
| `BytesIO`（32B） | POST CL=32，完整 | POST CL=32，完整 | 最终 `200` |
| 生成器（两段） | POST chunked，`b'REDIR-GEN-PART1-REDIR-GEN-PART2'` | POST chunked，**`b''`** | 最终 `200`（**目标跳空体，静默丢数据**） |
| `tell()` 返回 0 但**无 `seek`** 的自定义对象 | POST chunked，`b'NO-SEEK-FILE-BODY'` | **从未收到请求** | `UnrewindableBodyError: Unable to rewind request body for redirect.` |

另测 302：对 bytes 与生成器各发一次 `POST /r302/<tag>`，目标 `/target2/<tag>` 两次记录均为 **`GET`、无 body**（服务端记录 `method=GET, framing=none`），与 `sessions.py:250-258,384-385` 的"302 转 GET 并丢弃体"一致——此时 body 可重放性不再构成问题。

### 4.3 与仓库既有测试的对应

- `tests/test_requests.py:2007-2100` 用单元测试钉死了 requests 侧回卷契约：非流 body 的 `_body_position is None`（`:2007-2010`）、`BytesIO` 回卷（`:2012-2023`）、部分读取后记录偏移 4 并回卷（`:2025-2037`）、无 `seek`/`seek` 抛 OSError/`tell` 抛 OSError 三种情形均抛 `UnrewindableBodyError`（`:2039-2100`）。
- `tests/test_requests.py:2740-2747` `test_urllib3_retries` 验证挂载 `Retry(total=2, status_forcelist=[500])` 后持续 500 最终翻译为 `RetryError`。
- 本次实证补充的是这些单元/集成测试未直接覆盖的**三体型 × 两路径端到端矩阵**，结果与源码分析逐格一致。

---

## 5. 可重放边界与失效模式清单

1. **bytes/str 系（含 json、表单、multipart）——边界内完全安全**。体在 prepare 阶段物化或本身不可变，任何层数的重试/重定向都拿到相同字节。代价是内存；超大上传不应使用 `data=bytes` 或 `files=`（后者会把每个文件 `read()` 进内存，`models.py:238-239`）。
2. **可 seek 文件流——两条路径各自有回卷，实测均安全，但机制独立**。
   - requests 回卷服务于**重定向**（`_body_position`，`sessions.py:278-284`）；urllib3 回卷服务于**重试与 urllib3 原生重定向**（`body_pos`，`connectionpool.py:765`）。
   - 两个快照都取自各自入口处的 `tell()`；对"prepare 时位于偏移 0 的新文件"二者相同；对**部分读过**的文件，requests 记录的是 prepare 时刻偏移（`test_rewind_partially_read_body` 钉死为 4，`tests/test_requests.py:2025-2037`），urllib3 在首次 `urlopen` 入口记录的也是当时偏移——两者都不会把文件强行拨回 0。
   - 失效条件：文件在链路上被关闭/替换；`seek` 抛 OSError；对象的 `tell()` 不可用且走了特殊分支；跨进程/跨线程共享同一文件对象导致位置竞争（Digest auth 还用线程局部变量保存 pos，`auth.py:321-343`，说明位置状态是线程敏感的）。
   - 版本前提：requests 声明 `urllib3>=1.26,<3`（`pyproject.toml:21`）；本报告引用的 `body_pos` 回卷实现在实测环境 urllib3 2.0.7 中。若环境使用不含 `set_file_position` 的旧 urllib3，**urllib3 重试路径上的文件回卷会缺失**（requests 自己的重定向回卷不受影响）。
3. **一次性生成器/迭代器——边界外，且失败是静默的**。
   - urllib3 重试：耗尽后 `iter(body)` 为空，chunked 模式仍发终止块（`connection.py:398-414`），服务端看到一个合法的空请求体；若带 `Content-Length` 的自定义长度迭代器（不常见），则可能出现发送字节数与 CL 不符，触发 `http.client`/urllib3 的分帧错误。
   - requests 307/308 重定向：`_body_position=None` 使回卷判据为假（`sessions.py:278`），目标跳同样发空体；链路最终返回 200，调用方无法从状态码察觉上传内容丢失（实测 §4.2 最后一行）。
   - 301/302/303 反而是"安全"的：requests 直接丢体改 GET（`sessions.py:250-258`）。
   - 根因是生成器表达的是"一次性生产过程"而非"可重复读取的数据源"；重试/重定向要求的是**可重复供给**。
4. **`tell` 协议残缺的类文件对象——快速失败优于静默错误**。有 `tell` 无 `seek` 时 requests 在重定向前抛 `UnrewindableBodyError`（实测复现）；`tell()` 抛 OSError 时 `_body_position` 为哨兵 `object()`，保证 `rewindable=True` 并由 `rewind_body` 抛出明确异常（`models.py:617-620` + `utils.py:1144-1155`，注释见 `sessions.py:275-277`）。urllib3 侧对应实现会抛自己的 `UnrewindableBodyError`（`util/request.py:165-177`），对"有整数 pos 但无 seek"的边角还可能抛 `ValueError`（`util/request.py:178-181`）。
5. **默认配置没有传输重试**。裸 `requests.post` / `Session()` 挂的是 `Retry(0, read=False)`（`adapters.py:208-209`），连接错误直接翻译为 `ConnectionError` 等（`adapters.py:710-732`）；此时唯一的多跳重放是 requests 重定向。一旦用户挂载 `Retry` 打开重试，就进入 §3.1 的独立回卷边界，必须自行保证 body 可重放。
6. **方法白名单与幂等性是另一道独立闸门**。urllib3 默认只重试幂等方法（`retry.py:182-184`）；POST 上传若要享受状态码重试需显式 `allowed_methods`（官方文档示例正是如此，`docs/user/advanced.rst:1045-1050`），但放开白名单**不会让生成器变得可重放**——策略允许重试与体能够重放是两件事。
7. **`stream=True` 是响应侧参数，不影响请求体重放分类**（`adapters.py:637` 的 `stream` 只用于 `add_headers`/响应预载策略；请求体始终按上述分类处理），不要与"流式上传"混淆。

---

## 6. 工程结论与使用建议

按可重放性从强到弱选择请求体形态：

1. **小/中体积、需要重试或跟随 307/308 的上传**：直接传 `bytes`（或 `BytesIO` 并确保其位置语义）；multipart 用 `files=` 时注意文件会被整读。
2. **大文件上传且需要重定向/重试安全**：传以二进制模式打开的**真实文件对象**（`with open(path,'rb') as f: session.post(url, data=f, ...)`），依赖两套 seek 回卷；确保文件在整个 `send`/重定向链期间保持打开，不要传入后立即关闭。需要自定义重试时挂载 `Retry`，并按需把 `PUT` 纳入 `allowed_methods`（或 `allowed_methods=None`），同时评估服务端幂等性。
3. **只有生成器/流式数据源时**，把"一次性生成器"改造成以下任一可重放形态：
   - 物化为 `bytes`/`BytesIO`（牺牲内存）；
   - 包成**可重复迭代对象**：`__iter__` 每次返回一个从源头重建的新生成器（例如每次重新打开文件/重新查询游标）——此形态不依赖 `tell/seek`，两层在每次发送时重新 `iter` 即可重放；
   - 包成实现 `tell()/seek()` 的可重置文件类对象，使 requests 与 urllib3 的回卷都能工作；
   - 或在应用层自己捕获失败后**重新调用一次 `post`**（用工厂函数重建 body），而不是依赖库内重试。
4. **配置建议**：
   - 对不可重放的生成器体，不要配置会在请求发出后重试的 `read`/`status` 重试（或把重试限定在连接建立前的 `connect` 错误）；
   - 需要 307/308 保体跳转时，确认 body 是 seekable 或可重复迭代，否则要么接受"空体跳转"风险，要么显式处理 `UnrewindableBodyError`；
   - 不要依赖"requests 会在重试时帮我回卷文件"——重试回卷是 urllib3 在 `body_pos` 机制下完成的（urllib3 ≥1.26），requests 只在重定向路径回卷；两层职责不要张冠李戴。
5. **测试建议**：对上传链路用本地服务器注入 503×N 与 307 跳转，断言**每一跳服务端收到的完整字节**（而非只断言最终状态码），即可在 CI 中守住本报告的矩阵边界；仓库现有 `tests/test_requests.py:2007-2100` 与 `:2740-2747` 可作为起点。

---

## 7. 源码依据索引（可定位）

### requests 2.34.2（工作区 `src/requests/`）

| 事实 | 位置 |
|---|---|
| `PreparedRequest.body` / `_body_position` 字段与初始化 | `models.py:403,405,418,421-422` |
| `prepare()` 调用顺序，`prepare_body` 在 auth 之前 | `models.py:424-451`（`444`） |
| 流式体判定与排除 bytes/str/list/tuple/Mapping | `models.py:602-603` |
| 流式分支保留原对象、记录 `tell()` 起始位、失败哨兵 | `models.py:609-620` |
| 长度→Content-Length，无长度→chunked | `models.py:627-630` |
| 流式体与 files 互斥 | `models.py:622-625` |
| 非流分支：`_encode_files` / `_encode_params` / `prepare_content_length` | `models.py:631-650` |
| `json=` 序列化为 bytes | `models.py:588-599` |
| multipart 对文件对象 `fp.read()` 全量预读并编码为 bytes | `models.py:236-249`（`238-239,249`） |
| `PreparedRequest.copy()` 浅共享 body 与 `_body_position` | `models.py:456-465`（`462,464`） |
| `prepare_content_length` | `models.py:654-668` |
| `super_len`：`__len__`/fstat/`seek(0,2)`/剩余长度 | `utils.py:160-228` |
| `rewind_body`（requests 侧重定向回卷） | `utils.py:1139-1155` |
| `UnrewindableBodyError` 定义 | `exceptions.py:146-147` |
| `Session.request` 构造 Request 并 send | `sessions.py:623-651` |
| `Session.send`：选 adapter、发送、钩子、cookie、排空重定向 | `sessions.py:752-829`（`784,791,799,802-805,818-824`） |
| `resolve_redirects`：copy、消费响应、上限、close | `sessions.py:200-222`（`205,212,216-219,222`） |
| 301/302/303 清分帧头并置 `body=None` | `sessions.py:249-258` |
| cookie/auth/proxy 重建 | `sessions.py:260-273,309-368` |
| 回卷判据与调用 | `sessions.py:275-284` |
| 每跳以 `allow_redirects=False` 递归 send | `sessions.py:287-301`（`299`） |
| `rebuild_method`（303/302/301-POST → GET） | `sessions.py:370-392` |
| `should_strip_auth` 跨域凭证策略 | `sessions.py:154-184` |
| `max_redirects` 默认 30 | `sessions.py:484-489`；常量 `models.py:103` |
| `HTTPAdapter` 默认 `max_retries=0 → Retry(0, read=False)` | `adapters.py:81,201-211`（`208-209`） |
| 重试语义文档字符串（默认不重试） | `adapters.py:168-174` |
| `chunked` 计算 | `adapters.py:679` |
| `conn.urlopen(..., body=request.body, redirect=False, retries=self.max_retries, chunked=...)` | `adapters.py:696-708` |
| urllib3 异常到 requests 异常的翻译 | `adapters.py:710-746` |
| `build_response` 挂 `response.request/response.connection` | `adapters.py:365-401`（`398-399`） |
| Digest auth 保存 `tell()` 位置、401 回卷并用 `r.connection.send` 重发 | `auth.py:286-290,302,312,331-343` |
| 依赖约束 `urllib3>=1.26,<3` | `pyproject.toml:21` |
| 文档：流式上传、chunked 生成器、自动重试范式 | `docs/user/advanced.rst:349-363,371-379,1032-1051` |
| 回卷单元测试 | `tests/test_requests.py:2007-2100` |
| urllib3 重试集成测试 | `tests/test_requests.py:2740-2747` |

### urllib3 2.0.7（`/usr/lib/python3/dist-packages/urllib3/`）

| 事实 | 位置 |
|---|---|
| `Retry` 默认允许方法白名单（不含 POST） | `util/retry.py:182-184` |
| `Retry.__init__` 计数与 `allowed_methods/status_forcelist` | `util/retry.py:200-237` |
| `Retry.from_int`（Retry 实例原样返回） | `util/retry.py:269-285` |
| `is_retry`（白名单 + status_forcelist + Retry-After） | `util/retry.py:385-405` |
| `increment` 分类扣减、耗尽抛 `MaxRetryError`、返回新 Retry | `util/retry.py:426-521`（`445-479,505-517`） |
| `RETRY_AFTER_STATUS_CODES = {413,429,503}` | `util/retry.py:187` |
| `urlopen` 的 `body_pos` 参数与重试归一化 | `connectionpool.py:596-716`（`609,715-716`） |
| 入口记录/回卷文件位置 | `connectionpool.py:763-765` |
| `_make_request` 透传原始 body 给 `conn.request` | `connectionpool.py:381-506`（`497-506`） |
| 异常路径 `increment` + 递归重试（携带 `body_pos`） | `connectionpool.py:815-891`（`845-848,875-891`） |
| urllib3 原生重定向递归（requests 用 `redirect=False` 关闭） | `connectionpool.py:894-942` |
| 状态码重试递归（携带 `body_pos`） | `connectionpool.py:944-974` |
| `set_file_position` / `rewind_body` / `_FAILEDTELL` | `util/request.py:39-45,134-181` |
| `body_to_chunks`：bytes/str 单块；read 文件闭包；可迭代 `iter(body)`；buffer API | `util/request.py:189-256`（`215-217,220-234,237-245`） |
| `HTTPConnection.request` 分帧与逐块发送、chunked 终止块 | `connection.py:319-414`（`363,367-388,398-414`） |
| 读取块大小 `blocksize=16384` | `connection.py:140` |

---

## 8. 判据复核

- **文件流**：有位置协议（`tell/seek`），在 requests 重定向路径由 `PreparedRequest._body_position` + `rewind_body` 保证重放，在 urllib3 重试路径由 `body_pos` + `set_file_position` 保证重放；两套责任独立、实测均成立。
- **生成器**：一次性、无位置，两层均无法回卷；重试时重发空 chunked 体、307/308 重定向时目标跳收空体且可能仍返回 200；301/302/303 由 requests 丢体改 GET 而绕开。
- **bytes**：物化不可变值，在两层、任意次数尝试/跳转中逐字节可重放；multipart `files=` 与 json/表单同属此类（prepare 阶段已物化）。
- **PreparedRequest 与 urllib3 重试责任并用**：PreparedRequest 承载定型后的 body/头/`_body_position` 与 requests 侧重定向语义；`HTTPAdapter` 以 `body=request.body`、`retries=self.max_retries`、`redirect=False` 把两者缝合；urllib3 负责单次 `urlopen` 内的重试环与文件回卷，requests 负责跨响应的重定向环与自己的回卷；二者嵌套调用、各自计数、各自快照，共同构成流式上传的请求体重放边界。

流式上传与重试的请求体可重放边界，标记庚。
