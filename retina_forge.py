#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
项目名称: RetinaForge (iOS 自动化切图工具箱基座)
脚本功能: 批量多线程转换任意倍率 Retina 图片，并自动同步更新 Xcode Assets 的 Contents.json 配置

💡 【常用基本执行命令指南】 💡
--------------------------------------------------------------------------------
在开始前，请确保已经通过 pyenv 和 venv 配置好独立环境，并激活了虚拟环境 (激活命令: source .venv/bin/activate)


1️⃣  最常用：3x 图转成 2x 图 (默认行为)
    👉 命令: python retina_forge.py ./Assets.xcassets
    📝 说明: 自动将目录下所有 *@3x.png 缩放 2/3 并生成 *@2x.png，同时自动更新 Contents.json 中的 2x 槽位。

2️⃣  适配低配：3x 图转成 1x 图 (iOS 规范：1x图无任何 @ 后缀)
    👉 命令: python retina_forge.py ./Assets.xcassets --to-scale 1
    📝 说明: 将所有 *@3x.png 缩放 1/3 并生成标准无后缀的 *.png，同时自动将文件名同步到 Contents.json 的 1x 槽位。

3️⃣  强制全量刷新 (覆盖已存在的 2x 图片)
    👉 命令: python retina_forge.py ./Assets.xcassets --force
    📝 说明: 默认情况下如果 2x 图已存在会自动跳过。加入 -f 或 --force 会强行重新切图并覆盖。

4️⃣  安全覆盖：强制覆盖的同时，备份原有的旧 2x 图片
    👉 命令: python retina_forge.py ./Assets.xcassets --force --backup
    📝 说明: 覆盖已存在的目标文件前，会自动将原图备份为 *.png.bak，防止微调过的旧图丢失。

5️⃣  安全预览：仅查看会处理哪些文件，不实际写入磁盘 (Dry Run)
    👉 命令: python retina_forge.py ./Assets.xcassets --dry-run
    📝 说明: 仅在终端打印出映射关系和 JSON 更新预览，对磁盘和已有资源零破坏，适合批量操作前核对。

6️⃣  历史资产拯救：将项目里已有的 2x 图批量降级切出 1x 图
    👉 命令: python retina_forge.py ./Assets.xcassets --from-scale 2 --to-scale 1
    📝 说明: 脚本会改为扫描 *@2x.png，并将其缩放 1/2 后生成无后缀的 1x *.png 并更新 JSON。

7️⃣  极限体积压缩 (线上发布前打包优化)
    👉 命令: python retina_forge.py ./Assets.xcassets --optimize --compress 9 --force
    📝 说明: 开启 Pillow 极限体积无损优化并将压缩率提至最高。这会显著增加切图耗时，但能有效压榨打包体积。
================================================================================
"""
from __future__ import annotations
import argparse
import concurrent.futures
import os
import json
import shutil
import sys
import time
import re
from pathlib import Path
from typing import Tuple
from PIL import Image, UnidentifiedImageError

try:
    RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:
    RESAMPLE = Image.LANCZOS


def dst_path(src: Path, from_scale: int, to_scale: int) -> Path:
    """
    根据给定的原倍率和目标倍率，动态计算输出路径，完美适配 iOS 命名规范。
    """
    stem = src.stem
    suffix = src.suffix

    if from_scale == 1:
        base_stem = re.sub(r'@1[xX]$', '', stem)
        x_char = "x"
    else:
        match = re.search(rf'@{from_scale}([xX])$', stem)
        x_char = match.group(1) if match else "x"
        base_stem = re.sub(rf'@{from_scale}[xX]$', '', stem)

    if to_scale == 1:
        new_stem = base_stem
    else:
        new_stem = f"{base_stem}@{to_scale}{x_char}"

    return src.with_name(new_stem + suffix)


def update_contents_json(img_dir: Path, filename: str, scale: int) -> None:
    """
    安全地读取、解析并更新 iOS 资产目录 (.imageset) 下的 Contents.json 文件
    """
    json_path = img_dir / "Contents.json"
    scale_str = f"{scale}x"

    default_data = {
        "images": [
            {"idiom": "universal", "scale": "1x"},
            {"idiom": "universal", "scale": "2x"},
            {"idiom": "universal", "scale": "3x"}
        ],
        "info": {
            "author": "xcode",
            "version": 1
        }
    }

    data = default_data
    if json_path.exists():
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = default_data

    if "images" not in data or not isinstance(data["images"], list):
        data["images"] = []

    found = False
    for img_obj in data["images"]:
        if isinstance(img_obj, dict) and img_obj.get("scale") == scale_str:
            img_obj["filename"] = filename
            if "idiom" not in img_obj:
                img_obj["idiom"] = "universal"
            found = True
            break

    if not found:
        data["images"].append({
            "filename": filename,
            "idiom": "universal",
            "scale": scale_str
        })

    try:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        print(f"\n[警告] 无法更新 JSON 配置文件 {json_path.name}: {e}")


def convert(src: Path, dst: Path, optimize: bool, compress: int, from_scale: int, to_scale: int) -> Tuple[bool, str]:
    """
    终极体积优化版转换引擎：兼顾透明度保护与极端体积压榨
    """
    try:
        with Image.open(src) as img:
            # 记录原始图片的模式，以便后续做色彩空间的“逆向还原”
            original_mode = img.mode

            # 1. 临时转换：安全保留 P/LA/PA 模式的透明度，避免缩放后变黑
            if img.mode in ('P', 'PA', 'LA') or (img.mode == 'M' and 'transparency' in img.info):
                img = img.convert("RGBA")
            elif img.mode not in ("RGBA", "RGB", "L"):
                img = img.convert("RGBA")

            w, h = img.size
            factor = to_scale / from_scale
            nw = max(1, round(w * factor))
            nh = max(1, round(h * factor))

            if (nw, nh) != (w, h) or src != dst:
                # 高清缩放
                img = img.resize((nw, nh), RESAMPLE)

                # 2. 色彩空间逆向优化（体积压榨的核心）：
                # 如果原图是高效的索引色(P模式)，缩放后我们利用邻近法或自适应量化将其还原回 P 模式
                if original_mode == 'P':
                    # 转化为带透明通道调色板的高效 PNG-8 格式
                    img = img.convert("P", palette=Image.Palette.ADAPTIVE)
                elif original_mode == 'RGB' and img.mode == 'RGBA':
                    # 如果原图本就没有透明通道，强行转回 RGB 从而省掉 Alpha 通道的体积
                    img = img.convert("RGB")

            # 3. 剔除元数据与高强度保存
            # 通过剥离 icc_profile 并锁定最高压缩级别，彻底解决体积爆棚问题
            img.save(
                dst,
                "PNG",
                optimize=True,  # 强制开启霍夫曼树极限优化
                compress_level=9,  # 锁定最高级别 9 (无损，但消耗少许 CPU 算力)
                icc_profile=None  # 彻底剔除色彩配置文件，节省数 KB 到数十 KB 空间
            )

        if src.parent.suffix.lower() == ".imageset" or (src.parent / "Contents.json").exists():
            update_contents_json(src.parent, dst.name, to_scale)

        return True, src.name
    except (UnidentifiedImageError, PermissionError, OSError) as e:
        return False, f"{src.name}: {e}"


def job_wrapper(args_tuple) -> Tuple[bool, str]:
    """
    多线程任务包装器
    """
    s, d, backup, optimize, compress, from_scale, to_scale = args_tuple
    if backup and d.exists():
        try:
            shutil.copy2(d, d.with_suffix(d.suffix + ".bak"))
        except Exception as e:
            return False, f"备份失败 {d.name}: {e}"
    return convert(s, d, optimize, compress, from_scale, to_scale)


def main():
    p = argparse.ArgumentParser(description="RetinaForge: Universal Retina Image Converter with iOS Assets Support")
    p.add_argument("folder", help="目标文件夹路径")
    p.add_argument("--from-scale", type=int, default=3, help="源图片倍率 (默认: 3)")
    p.add_argument("--to-scale", type=int, default=2, help="目标图片倍率 (默认: 2)")
    p.add_argument("-f", "--force", action="store_true", help="强制覆盖已存在的目标文件")
    p.add_argument("--dry-run", action="store_true", help="仅预览，不实际修改或写入任何文件")
    p.add_argument("--backup", action="store_true", help="若目标文件已存在且被覆盖，先备份为 .bak")
    p.add_argument("--compress", type=int, default=6, choices=range(10), help="PNG 压缩等级 (0-9，默认 6)")
    p.add_argument("--optimize", action="store_true", help="启用极限体积优化 (会显著降低处理速度)")
    p.add_argument("--workers", type=int, default=os.cpu_count() or 4, help="并发线程数")
    a = p.parse_args()

    if a.from_scale < 1 or a.to_scale < 1:
        sys.exit("错误: 倍率参数必须是大于等于 1 的整数")

    root = Path(a.folder).resolve()
    if not root.is_dir():
        sys.exit(f"目录不存在: {root}")

    if a.from_scale == 1:
        all_files = list(root.rglob("*.png"))
        files = []
        for f in all_files:
            if not re.search(r'@[2-9][xX]$', f.stem.lower()):
                files.append(f)
    else:
        files = sorted(list(root.rglob(f"*@[{a.from_scale}][xX].png")))

    if not files:
        print(f"未找到对应的 {a.from_scale}x 图片文件。")
        return

    print(f"扫描完成：共发现 {len(files)} 个待检查的 {a.from_scale}x 文件")

    todo = []
    skipped = 0
    for f in files:
        d = dst_path(f, a.from_scale, a.to_scale)
        if f == d:
            continue
        if d.exists() and not a.force:
            skipped += 1
            continue
        todo.append((f, d, a.backup, a.optimize, a.compress, a.from_scale, a.to_scale))

    if a.dry_run:
        print(f"\n[Dry-Run] 转换预览 ({a.from_scale}x -> {a.to_scale}x)：")
        for s, d, *rest in todo:
            print(f"  {s.relative_to(root)} -> {d.name} (同时将更新所在目录的 Contents.json)")
        print(f"\n共 {len(todo)} 个文件将被处理，{skipped} 个文件被跳过。")
        return

    if not todo:
        print(f"没有需要处理的文件。({skipped} 个文件已跳过)")
        return

    start = time.perf_counter()
    ok = fail = 0
    errors = []

    try:
        from tqdm import tqdm
        use_tqdm = True
    except ImportError:
        use_tqdm = False

    print(f"\n开始并行处理 (模式: {a.from_scale}x -> {a.to_scale}x, 并发数: {a.workers})...")

    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
        futures = {ex.submit(job_wrapper, task): task for task in todo}

        if use_tqdm:
            progress = tqdm(total=len(futures), unit="张", desc="进度")

        for future in concurrent.futures.as_completed(futures):
            success, msg = future.result()
            if success:
                ok += 1
            else:
                fail += 1
                errors.append(msg)

            if use_tqdm:
                progress.update(1)

    if use_tqdm:
        progress.close()

    elapsed = time.perf_counter() - start
    print("\n========== 完成 ==========")
    print(f"成功 : {ok} (对应的 Contents.json 已同步更新配置)")
    print(f"跳过 : {skipped}")
    print(f"失败 : {fail}")
    print(f"耗时 : {elapsed:.2f}s")

    if errors:
        print("\n失败详情：")
        for e in errors:
            print(" -", e)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n用户取消。")
        sys.exit(130)