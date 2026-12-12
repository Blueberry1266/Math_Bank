# MathBank

本地 LaTeX 数学题库：题目、答案、图片、分类、标签、教案、组卷和 PDF 导出。

## 更新现有项目

把更新包里的文件复制到原来的 `math_question_bank` 文件夹，替换同名代码文件。
保留原有 `mathbank.sqlite3` 和 `uploads`。本更新包没有附带数据库或个人上传资料。
自行修改过的 `.gitignore` 或 README 请先保留副本再合并。

## 第一次安装

先安装 Python，建议 3.11 或更新版本；安装脚本支持 3.9 及以上。
在项目目录运行：

```bash
python3 install_mathbank.py
```

Windows 可使用 `py -3 install_mathbank.py`。
也可以在 macOS 双击 `Install.command`，Windows 双击 `Install.bat`。
macOS 如提示没有执行权限，在终端运行 `sh Install.command`。

安装脚本会创建 `.venv`，安装 Python 依赖，检查已有 XeLaTeX；没有 TeX 环境时下载安装官方 TinyTeX，
通过 `tlmgr` 补齐 `tex-requirements.txt` 中的宏包，再使用当前程序的 LaTeX 导言区编译中文、公式和图形示例。
首次安装需要联网。已有系统 TeX 环境如需要管理员权限或跨年度升级，脚本会报告错误，不会自动执行 sudo 或跨年度升级。

只安装浏览、编辑题库所需的 Python 依赖：

```bash
python3 install_mathbank.py --python-only
```

`requirements.txt` 是 pip 的依赖清单；`tex-requirements.txt` 由安装脚本交给 tlmgr 处理。
TinyTeX 官方说明：https://yihui.org/tinytex/#installation

## 启动

双击 macOS 的 `Start.command` 或 Windows 的 `Start.bat`，或运行：

```bash
python3 start_mathbank.py
```

启动器会使用项目的 `.venv`、设置本次运行的 TeX 工具路径并打开浏览器。
默认地址为 `http://127.0.0.1:5000`；修改端口可用 `python3 start_mathbank.py --port 5001`。
主程序为 `Math_Bank.py`，不是旧说明中的 `app.py`。

程序运行期间修改并保存 `Math_Bank.py` 后，刷新网页即可加载新功能和模板。
更新在页面请求之间完成，沿用同一个数据库、登录会话和退出按钮，不会因刷新触发 GitHub 同步。
新代码加载失败时继续使用上一版，并在页面显示原因；修好代码后再次刷新即可。
刷新前请先保存题目表单，教案请等到显示“已自动保存”。
修改启动器、运行服务或同步模块（如 `mathbank_runtime.py`）以及安装依赖后，仍需重新启动程序。
首次安装这项刷新更新功能也需要重启一次。

## LaTeX 正文与图片

题干和答案中填写 LaTeX 正文，不要包含 `\documentclass`、`\begin{document}` 或 `\end{document}`。例如：

```tex
已知函数
\[
f(x)=x^2\sin x.
\]
\begin{enumerate}
\item 求 $f'(x)$；
\item 求函数的驻点。
\end{enumerate}
```

上传图片后，可在题干或答案中引用上传路径，例如：

```tex
\includegraphics[width=0.7\textwidth]{problem_images/2026/08/xxxx_diagram.png}
```

来源分类（如 STEP、A-Level、MAT）、具体来源、题目类型和 Tag 分开管理，便于后续筛选和组卷。

教案中可用 `\AnswerLines{5}` 插入 5 条灰色答题横线，将数字改为需要的非负整数即可。
编辑器支持此命令的自动补全，也可从教案的“更多工具 → 答题横线（行数）”插入。
横线样式与题目区相同，支持自动跨页，并会保留在 PDF 和 LaTeX 导出中。

## 在你的电脑上启用 GitHub 同步

目标仓库：https://github.com/Blueberry1266/Math_Bank

网页上传不会自动关联本地文件夹。首次需要安装 Git，并通过 Git Credential Manager、
GitHub CLI 的 Git 登录配置或 SSH 完成 GitHub 身份验证。
HTTPS 推送不能使用 GitHub 账户密码；不要把访问令牌写进代码或仓库地址。

在项目目录运行一次：

```bash
python3 mathbank_sync.py connect https://github.com/Blueberry1266/Math_Bank.git
```

尚未设置 Git 提交身份时：

```bash
python3 mathbank_sync.py connect https://github.com/Blueberry1266/Math_Bank.git --name "你的提交姓名" --email "你的提交邮箱"
```

也可以安装时一起配置：

```bash
python3 install_mathbank.py --github https://github.com/Blueberry1266/Math_Bank.git
```

连接命令检查远程访问，采用远程默认分支与已有提交历史，保留本地工作文件。
连接本身不推送，首次“保存并退出”才提交和推送；远程读取成功不等于已验证推送权限。
本机开关保存在 Git 忽略的 `.mathbank-sync.json` 中；别人下载代码后默认不会向你的仓库上传。

```bash
python3 mathbank_sync.py status
python3 mathbank_sync.py sync
python3 mathbank_sync.py disable
```

## 保存并退出

题目和其他表单请先使用页面原有的保存功能保存编辑，再点击顶部的“保存并退出”。
教案页面会在退出前等待教案内容和教材页码保存成功。

启用同步后，程序检查仓库和远端更新，将已提交的 SQLite WAL 内容写回数据库，
只提交规定的项目代码、`static`、`mathbank.sqlite3` 和 `uploads`，普通推送成功后退出。
不会强制推送或自动合并不同版本的数据库；没有新修改时不创建空提交。
之前上传失败而保留的本地提交也会重试推送。

网络、身份验证、权限或远端冲突导致失败时，页面显示错误并保持程序运行。
可以“重试同步并退出”或“仅保存在本机并退出”；本地内容和已有本地提交会保留。

关闭浏览器标签页不会关闭程序或触发同步。
Ctrl+C 和常见正常终止信号会尝试同步；强制结束进程、断电和崩溃无法保证触发。
可靠的退出方式是页面上的“保存并退出”。

## 文件与限制

- `mathbank.sqlite3` 保存题库，`uploads` 保存图片与教材，`static` 保存界面资源。
- `.venv`、缓存、本机配置、日志和旧备份不自动提交。
- 超过 100 MiB 的单个文件会阻止本次自动同步，并报告文件名。
- 上传的资料由目标仓库的可见性控制，并进入 Git 提交历史。
- 适合单机维护。其他电脑或网页端的更新需要先手动处理，尤其是 SQLite 数据库的不同版本。
- 有手动暂存的修改或未完成的合并时，自动同步暂停，不影响这些手动 Git 工作。
- 同步被强制终止后，可能遗留 `.mathbank-local/sync.lock`；确认没有同步进程后再删除该锁。

安装日志：`.mathbank-local/installation-tex.log`。
最近同步结果：`.mathbank-local/sync-status.json`。

题库使用 SQLite，适合个人或受信任的小团队本地维护。不要在未配置身份认证和访问控制的情况下将应用公开部署到互联网；允许输入原始 LaTeX，PDF 编译虽禁用了 shell escape，公开服务仍应使用隔离环境，并加入适当的上传检查。

## 本次验证范围

使用真实的本地 Git 裸仓库验证了数据库与附件恢复、旧提交历史衔接、失败后重试、远端变化保护和手动暂存保护；
实际应用的模板与退出路由、教案保存顺序也已测试。
刷新更新另验证了同时间戳修改、教案与附件保留、会话与退出令牌保留、更新失败后恢复，以及刷新不触发同步。
当前 25 项自动化测试中 24 项通过；1 项因执行环境禁止绑定本地端口而跳过，另有实际应用 WSGI 集成测试覆盖请求处理；
Python 依赖安装与本机 XeLaTeX 中文、公式和图形编译检查通过。
本机工作副本已连接到上述 GitHub 仓库的 `main` 分支，并启用了保存并退出同步；连接时没有推送。
真实 GitHub 推送、首次在线下载 TinyTeX 和 Windows 安装流程尚未实机验证。

开发测试：`python -m unittest discover -s tests -v`；编辑器保存顺序测试额外使用 Node，未安装时自动跳过。
