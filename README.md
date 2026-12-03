# MathBank — LaTeX 数学题库 MVP

这是一个可以直接本地运行的第一版数学题库网站。

## 已实现的功能

- 所有题目统一进入“总题库”
- 题目正文用 LaTeX 保存
- 答案用 LaTeX 保存
- 网页端使用 MathJax 渲染数学公式
- 支持 `\textbf`、`\textit`、`\underline`、简单列表等常用正文命令
- 支持上传图片，并在题干 / 答案中用 `\includegraphics` 插入
- 来源分类，例如 A-Level、STEP、MAT
- 一道题可以同时属于多个题目类型，例如“导数 + 不等式”
- 自定义 Tag
- Tag 可以设置为“显示”或“隐藏”；隐藏 Tag 仍然可以作为筛选条件
- 每道题可记录更详细的来源，例如 `STEP 2023 II Q5`
- 难度 1–5
- 答案可默认隐藏，并可在题目页点击显示 / 隐藏
- 搜索与筛选
- 选题篮
- 手动调整所选题目的顺序
- 将所选题目导出成 PDF
- PDF 可选择“只导出题目”或“题目 + 答案”
- 分类和 Tag 可直接在网页中添加，不需要改代码

## 运行环境

建议使用 Python 3.11 或更新版本。

### 1. 创建虚拟环境

```bash
cd math_question_bank
python3 -m venv .venv
source .venv/bin/activate
```

Windows：

```powershell
.venv\Scripts\activate
```

### 2. 安装 Python 依赖

```bash
pip install -r requirements.txt
```

### 3. 启动

```bash
python app.py
```

然后打开：

```text
http://127.0.0.1:5000
```

数据库 `mathbank.sqlite3` 会在第一次运行时自动建立。

## PDF 导出额外要求

因为你的原始内容本身就是 LaTeX，这一版没有把网页“截图”成 PDF，而是直接生成 `.tex` 再由 XeLaTeX 编译，公式质量会更好。

macOS 推荐安装 MacTeX，并确认：

```bash
xelatex --version
```

Linux 可安装 TeX Live；需要包含 `ctex`、`amsmath`、`graphicx`、`tcolorbox` 等常用包。

## LaTeX 输入示例

题干可以写：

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

答案可以写：

```tex
由乘积法则，
\[
f'(x)=2x\sin x+x^2\cos x.
\]
```

这里输入的是 **LaTeX 正文**，不要输入完整的：

```tex
\documentclass{...}
\begin{document}
...
\end{document}
```

## 图片

编辑题目时上传图片，保存后页面会显示类似：

```tex
\includegraphics[width=0.7\textwidth]{problem_images/2026/08/xxxx_diagram.png}
```

复制进题干或答案即可。

## 为什么第一版这样设计

数据库先用 SQLite，适合个人题库，也不需要额外安装数据库服务。以后如果题量或用户量很大，可以迁移到 PostgreSQL。

来源和题目类型分开：

- `Source`：STEP / A-Level / MAT / 自编
- `Source detail`：STEP 2023 II Q5
- `Problem type`：导数 / 几何 / 数论 / 概率
- `Tag`：易错 / 好题 / 需要构造 / 二刷 / 内部备注

这样后期筛选和自动组卷会比把所有内容都塞进 Tag 更容易维护。

## 第一版尚未做的生产功能

这个版本定位为“个人 / 受信任小团队 MVP”。如果以后公开放到互联网，建议继续加入：

- 登录和用户权限
- CSRF 防护
- PostgreSQL
- 自动备份
- 图片大小、格式和病毒检查
- PDF 编译 Docker 沙箱
- LaTeX 命令白名单
- 题目修改历史
- 分值、预计用时
- 随机抽题 / 按规则自动组卷
- PDF 模板（页眉、页脚、学校 Logo、答题空间）
- 批量导入 `.tex` / CSV / Excel
- 一题多来源
- 多级题型树

尤其需要注意：允许用户输入原始 LaTeX 时，公开部署不能直接信任输入。当前 PDF 编译已经使用 `-no-shell-escape`，但公开服务仍建议放进隔离容器。
