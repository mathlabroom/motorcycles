import gzip
import json
import os
import re
import subprocess
import time
import urllib.parse
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

DEFAULT_DOMAIN_POOL = [
    "https://pog.dpgc4.beauty",
    "https://dpgc7.top",
    "https://dpgc8.skin",
]


# --- 1. 通知与备份函数 ---
def send_wechat(title, content):
  push_key = os.getenv("PUSH_KEY")
  if not push_key:
    print("⚠️ 未配置 PUSH_KEY，取消微信推送")
    return

  url = f"https://sctapi.ftqq.com/{push_key}.send"
  data = {"title": title, "desp": content}
  try:
    import requests

    res = requests.post(url, data=data, timeout=10)
    if res.status_code == 200:
      print("🔔 微信通知发送成功")
  except Exception as e:
    print(f"❌ 微信通知发送失败: {e}")


def git_push_backup(count):
  try:
    subprocess.run(
        ["git", "config", "--local", "user.email", "action@github.com"],
        check=True,
    )
    subprocess.run(
        ["git", "config", "--local", "user.name", "GitHub Action"], check=True
    )
    subprocess.run(["git", "add", "."], check=True)
    msg = f"自动备份: 累计新增 {count} 条资源并同步配置"
    subprocess.run(["git", "commit", "-m", msg], check=False)
    print("🔄 正在同步远程仓库状态...")
    subprocess.run(["git", "pull", "origin", "main", "--rebase"], check=True)
    subprocess.run(["git", "push", "origin", "main"], check=True)
    print("🚀 [同步成功] 数据已推送至仓库")
  except Exception as e:
    print(f"⚠️ [同步跳过] 遇到冲突或网络问题: {e}")
    subprocess.run(["git", "rebase", "--abort"], check=False)


# --- 2. curl 抓取与 m3u8 提取 ---
def curl_fetch(url, connect_timeout=6, max_time=12):
  ua = (
      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36"
  )
  cmd = (
      f'curl -k -s -L --connect-timeout {connect_timeout} '
      f'--max-time {max_time} -A "{ua}" "{url}"'
  )
  try:
    proc = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    return proc.stdout or ""
  except Exception:
    return ""


def extract_m3u8_link(html_text):
  if not html_text:
    return ""
  m3u8 = ""
  m3u8_json_match = re.search(r"player_data\s*=\s*(\{.*?\})", html_text)
  if m3u8_json_match:
    try:
      json_data = json.loads(m3u8_json_match.group(1))
      m3u8 = json_data.get("url", "").replace("\\/", "/").replace("\\", "")
    except Exception:
      pass

  if not m3u8:
    m3u8_match = re.search(
        r'"url"\s*:\s*"([^"]+\.m3u8[^"]*)"', html_text, re.I
    )
    if m3u8_match:
      m3u8 = m3u8_match.group(1).replace("\\/", "/").replace("\\", "")

  if m3u8 and "%" in m3u8:
    m3u8 = urllib.parse.unquote(m3u8)

  return m3u8 if m3u8.startswith("http") else ""


def build_list_url(base_url, cat_id, page):
  return f"{base_url.rstrip('/')}/cn/home/web/index.php/vod/type/id/{cat_id}/page/{page}.html"


# --- 3. 存盘逻辑 ---
def save_and_update(path, new_lines, db_list, db_path):
  items_dict = {}

  if os.path.exists(path):
    with open(path, "r", encoding="utf-8") as f:
      content = f.read()
      blocks = re.findall(r"(#EXTINF:.*?)(?=#EXTINF:|$)", content, re.S)
      for block in blocks:
        clean_block = block.strip()
        if clean_block:
          title_line = clean_block.split("\n")[0].strip()
          items_dict[title_line] = clean_block

  for item in new_lines:
    item = item.strip()
    if item:
      title_line = item.split("\n")[0].strip()
      items_dict[title_line] = item

  sorted_keys = sorted(items_dict.keys(), reverse=True)

  with open(path, "w", encoding="utf-8") as f:
    f.write("#EXTM3U\n")
    for k in sorted_keys:
      f.write(items_dict[k] + "\n")

  gz_m3u8_path = path + ".gz"
  try:
    with open(path, "rb") as f_in:
      with gzip.open(gz_m3u8_path, "wb") as f_out:
        f_out.writelines(f_in)
    print(
        f"      🗜️ 列表【{os.path.basename(path)}】已成功额外打包为 .gz 压缩源文件。"
    )
  except Exception as e:
    print(f"      ⚠️ 压缩 .m3u8.gz 失败: {str(e)}")

  with open(db_path, "w", encoding="utf-8") as f:
    json.dump(db_list, f, ensure_ascii=False, indent=4)


# --- 4. 核心收割逻辑 ---
def rescue_domain(config, cat, page=1):
  domain_pool = config.get("DOMAIN_POOL") or DEFAULT_DOMAIN_POOL
  current_base = config["BASE_URL"].rstrip("/")
  for domain in domain_pool:
    d_clean = domain.rstrip("/")
    if d_clean == current_base:
      continue
    html = curl_fetch(build_list_url(d_clean, cat["id"], page))
    if html and ("vod" in html or "thumb" in html):
      config["BASE_URL"] = d_clean
      save_config_new(config)
      print(f"🔄 域名已自动切换至可用节点: {d_clean}")
      return d_clean, html
  return None, ""


def crawl_category(cat, config, stop_days):
  cat_id, cat_name = cat["id"], cat["name"]
  db_file = f"./{cat_name}.json"
  save_dir = "./VideoResults"
  save_path = f"{save_dir}/{cat_name}.m3u8"
  os.makedirs(save_dir, exist_ok=True)

  db = (
      json.load(open(db_file, "r", encoding="utf-8"))
      if os.path.exists(db_file)
      else []
  )
  db_set = set(str(i) for i in db)

  print(
      f"\n📂 启动分类: 【{cat_name}】(ID: {cat_id}) | 库内: {len(db_set)} | 域名:"
      f" {config['BASE_URL']}"
  )
  stats = {"new": 0, "existed": len(db_set)}
  all_new_entries = []

  stop_date_threshold = (
      "00-00"
      if stop_days > 365
      else (datetime.now() - timedelta(days=stop_days)).strftime("%m-%d")
  )

  try:
    for p in range(1, 10000):
      url = build_list_url(config["BASE_URL"], cat_id, p)
      html_text = curl_fetch(url)

      if not html_text and p == 1:
        new_base, rescued_html = rescue_domain(config, cat, p)
        if rescued_html:
          html_text = rescued_html

      if not html_text:
        print(f"🏁 第 {p} 页无响应内容，停止该分类。")
        break

      soup = BeautifulSoup(html_text, "html.parser")
      items = soup.find_all("li", class_="thumb") or soup.find_all("li")
      if not items:
        print(f"🏁 第 {p} 页未发现任何列表项，判定分类结束。")
        break

      print(f"🌐 正在扫描第 {p} 页（共 {len(items)} 项）...")
      found_old_content = False

      for li in items:
        title_tag = li.find("a")
        if not title_tag:
          continue

        img_tag = li.find("img")
        title = (
            img_tag.get("alt", "").strip()
            if img_tag and img_tag.get("alt")
            else title_tag.get_text(strip=True)
        )
        cover_url = (
            (
                img_tag.get("data-original")
                or img_tag.get("data-src")
                or img_tag.get("src")
                or ""
            ).strip()
            if img_tag
            else ""
        )
        href = title_tag.get("href", "").strip()
        if not title or not href or "javascript" in href.lower():
          continue

        date_val = "01-01"
        date_tag = li.find("span", class_="added")
        if date_tag:
          date_matches = re.findall(r"(\d{2}-\d{2})", date_tag.get_text(strip=True))
          if date_matches:
            date_val = date_matches[-1]

        if p > 3 and stop_date_threshold != "00-00" and date_val != "01-01":
          if date_val < stop_date_threshold:
            print(f"⏱️ 探测到旧日期 {date_val}，收割完成。")
            found_old_content = True
            break

        v_id_match = re.search(r"id/(\d+)", href)
        if not v_id_match:
          continue
        v_id = v_id_match.group(1)
        if v_id in db_set:
          continue

        play_link = urllib.parse.urljoin(config["BASE_URL"] + "/", href)
        p_html = curl_fetch(play_link, connect_timeout=5, max_time=10)
        m3u8 = extract_m3u8_link(p_html)

        if m3u8:
          item_entry = (
              f'#EXTINF:-1 tvg-logo="{cover_url}",{title} [{date_val}]\n{m3u8}\n'
          )
          all_new_entries.append(item_entry)
          db.append(v_id)
          db_set.add(v_id)
          stats["new"] += 1
          print(f"   ✅ [嗅探成功] {date_val} | {title[:20]}...")

          if stats["new"] > 0 and stats["new"] % 1000 == 0:
            print("📦 累计 1000 条，同步中...")
            save_and_update(save_path, all_new_entries, db, db_file)
            git_push_backup(stats["new"])
            all_new_entries = []

        time.sleep(0.5)

      if found_old_content:
        break
      time.sleep(1.2)

  except KeyboardInterrupt:
    print("\n\n🛑 检测到手动中断（Ctrl+C）！正在准备紧急存盘...")
  finally:
    if all_new_entries:
      print(
          f"💾 正在写入缓存中的 {len(all_new_entries)} 条资源至硬盘..."
      )
      save_and_update(save_path, all_new_entries, db, db_file)
    else:
      print("ℹ️ 无新数据需要保存。")

  return stats


# --- 5. E2 Bouquet 转换 ---
def convert_to_e2_bouquets(report_list=None):
  base_dir = "./VideoResults"
  output_dir = "./E2_Bouquets"
  os.makedirs(output_dir, exist_ok=True)

  if not os.path.exists(base_dir):
    print("⚠️ 未找到 VideoResults 目录，取消转换")
    return

  m3u8_files = [f for f in os.listdir(base_dir) if f.endswith(".m3u8")]
  if not m3u8_files:
    print("⚠️ VideoResults 目录下未发现任何 .m3u8 文件")
    return

  report_dict = (
      {r["name"]: r.get("new", 0) for r in report_list if isinstance(r, dict)}
      if report_list
      else {}
  )

  for idx, m3u8_file in enumerate(m3u8_files):
    cat_name = m3u8_file[:-5]
    m3u8_path = os.path.join(base_dir, m3u8_file)
    tv_path = os.path.join(output_dir, f"subbouquet.{cat_name}.tv")
    gz_path = tv_path + ".gz"

    if report_dict.get(cat_name, 0) == 0 and os.path.exists(gz_path):
      print(
          f"      ℹ️ 分类【{cat_name}】今日无新增，跳过 E2 转换与打包。"
      )
      continue

    print(
        f"      🗜️ 分类【{cat_name}】探测到新资源，正在刷新 .tv 并打包"
        " .tv.gz..."
    )
    output_lines = [f"#NAME {cat_name}"]
    sid = 1
    hex_id = hex(200 + idx)[2:].upper()

    try:
      with open(m3u8_path, "r", encoding="utf-8", errors="ignore") as f:
        current_title = "未命名频道"
        for line in f:
          line = line.strip()
          if not line or line.startswith("#EXTM3U"):
            continue
          if line.startswith("#EXTINF:"):
            parts = line.split(",", 1)
            if len(parts) > 1:
              current_title = parts[1].strip()
          elif line.startswith("http"):
            h_sid = hex(sid)[2:].upper().zfill(4)
            escaped_url = line.replace(":", "%3a").replace("%3A", "%3a")
            output_lines.append(
                f"#SERVICE 4097:0:1:{h_sid}:{hex_id}:0:0:0:0:0:{escaped_url}:{current_title}"
            )
            output_lines.append(f"#DESCRIPTION {current_title}")
            sid += 1
            current_title = "未命名频道"

      with open(tv_path, "w", encoding="utf-8") as f:
        f.write("\n".join(output_lines) + "\n")

      with open(tv_path, "rb") as f_in:
        with gzip.open(gz_path, "wb", compresslevel=9) as f_out:
          f_out.writelines(f_in)
    except Exception as e:
      print(f"      ❌ 分类【{cat_name}】转换/打包失败: {e}")

  print(
      f"📺 [E2 转换成功] 已在 {output_dir} 目录下同步变动分类的节目单！"
  )


# --- 6. 配置加载与保存 ---
def save_config_new(cfg, config_path="config_new.json"):
  try:
    with open(config_path, "w", encoding="utf-8") as f:
      json.dump(cfg, f, indent=4, ensure_ascii=False)
  except Exception:
    pass


def load_config_new():
  config_path = "config_new.json"
  default_config = {
      "BASE_URL": DEFAULT_DOMAIN_POOL[0],
      "DOMAIN_POOL": DEFAULT_DOMAIN_POOL,
      "CATS": [
          {"id": "20", "name": "国产自拍"},
          {"id": "21", "name": "强奸乱伦"},
          {"id": "22", "name": "男同女同"},
          {"id": "23", "name": "重口味"},
          {"id": "24", "name": "日本AV"},
          {"id": "25", "name": "无码视频"},
          {"id": "26", "name": "有码视频"},
          {"id": "27", "name": "中文字幕"},
          {"id": "28", "name": "欧美极品"},
          {"id": "29", "name": "三级伦理"},
          {"id": "30", "name": "动漫精品"},
      ],
      "STOP_DAYS_AGO": 1,
  }

  if os.path.exists(config_path):
    try:
      with open(config_path, "r", encoding="utf-8") as f:
        loaded = json.load(f)
        for k, v in default_config.items():
          loaded.setdefault(k, v)
        return loaded
    except Exception:
      return default_config

  save_config_new(default_config, config_path)
  return default_config


# --- 7. 主程序入口 ---
if __name__ == "__main__":
  start_time = time.time()
  config = load_config_new()
  stop_days = config.get("STOP_DAYS_AGO", 1)

  report = []
  print("🚀 启动收割程序（curl 增强版）")
  print(f"🔗 初始域名: {config['BASE_URL']}")
  print(f"⏱️ 截止天数阈值: {stop_days} 天")
  print("-" * 50)

  try:
    for cat in config.get("CATS", []):
      try:
        res = crawl_category(cat, config, stop_days)
        report.append({"name": cat["name"], **res})
      except KeyboardInterrupt:
        print(f"\n⚠️ 手动跳过分类: {cat['name']}")
        continue
      except Exception as e:
        print(f"❌ 分类 {cat['name']} 运行出错: {e}")
        continue
  finally:
    print(
        f"\n{'='*30}\n收割总结 (今日日期:"
        f" {datetime.now().strftime('%m-%d')})\n{'='*30}"
    )
    total_all = (
        sum(r.get("new", 0) for r in report if isinstance(r, dict))
        if report
        else 0
    )
    summary_text = "\n".join(
        [f"- {r['name']}: +{r['new']}" for r in report] if report else []
    )

    if total_all > 0:
      print("🔄 正在启动按需精准增量打包...")
      try:
        convert_to_e2_bouquets(report)
      except Exception as e:
        print(f"⚠️ E2 转换或压缩失败: {e}")

      print(f"\n📊 详细汇总:\n{summary_text}")

      if os.getenv("GITHUB_ACTIONS") == "true":
        msg_title = f"🚀 今日收割完成！新增 {total_all} 条"
        msg_content = (
            f"### 📥 自动收割汇总\n\n{summary_text}\n\n---\n📅 结束时间："
            f"{datetime.now().strftime('%m-%d %H:%M')}"
        )
        send_wechat(msg_title, msg_content)

      git_push_backup(total_all)
    else:
      if report:
        print("\n".join([f"- {r['name']}: 0" for r in report]))
      print(
          "\nℹ️ 库内无任何数据更新，跳过写入、压缩与 Git 同步。"
      )

    print(f"✅ 流程全部结束，耗时: {time.time()-start_time:.1f}s")
