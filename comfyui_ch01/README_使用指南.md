# 《勘山记》第一章《秋雨封井》· ComfyUI 2K 60fps 全自动换装+工具锁图+多角色配音指南

---

## 一、先说结论：怎样做出来「全部（含换装 + 工具道具统一 + 五角色配音 + 2K 60fps）」？

### 方案 A（强烈推荐 · 全自动一键出整集）
解压 **[勘山记_第01章_ComfyUI全自动2K60fps含配音包.zip](../勘山记_第01章_ComfyUI全自动2K60fps含配音包.zip)** 到你的 ComfyUI 电脑，启动 ComfyUI（默认 `http://127.0.0.1:8188`），执行：

```bash
pip install edge-tts
python3 run_ch01_auto.py --server http://127.0.0.1:8188 --mode auto --auto-rain-sfx --burn-subtitles
# 12~16GB 显存请额外加 --low-vram
```

脚本会自动串联 **六大阶段**：
1. **Stage 1 (`chars`)**：自动读取包里已预置好的 **8 张高清图**（4 主角近景人脸 `char_*.png` + 4 主角常服正/侧/背三视图 `turnaround_*.png`）并上传到 `ComfyUI/input/`；
2. **Stage 1B (`wardrobe_props`)**：在你的 ComfyUI 里用 `FLUX.1 Kontext` **锁死沈砚同一张脸**，自动生成 2 套场景换装三视图（`turnaround_shenyan_well.png` 井下脱袍灰布短打、`turnaround_shenyan_indoor.png` 室内解箱素衣）以及 2 张高清道具表（`props_surveyor_tools.png` 走山人 6 件勘舆工具、`props_plot_artifacts.png` 4 件核心剧情法器线索），全部自动上传；
3. **Stage 2 (`audio`)**：自动合成 20 镜五角色中文神经配音（旁白 / 沈砚 / 顾小舟 / 周伯温 / 陈鹤年）；
4. **Stage 3 (`keyframes`)**：按每镜专属 `ref_chain` 自动启用 **0 / 1 / 2 / 3 路 `ReferenceLatent` 串联**（同时锁死「人脸 + 当前场景换装三视图 + 当前场景道具表」），确保每换一个场景，衣服和手里工具精准切换且跨镜不穿帮；
5. **Stage 4 (`videos`)**：Wan 2.2 14B 双专家 MoE 图生视频 + 2K 超分（装有 RIFE 插件自动直出 60fps）；
6. **Stage 5 (`assemble`)**：2K (`1440×2560`) 60fps 补帧 + 音画时长自动对齐（绝不截断台词）+ 秋雨环境音 + 精准中文字幕拼接成完整 MP4。

---

## 二、全 20 镜「场景服装切换 & 工具道具锁定」对照表

| 镜头 | 场景与事件 | 服装形态切换 | 锁定工具与关键道具 | 自动挂载的 3 路参考图 |
| :--- | :--- | :--- | :--- | :--- |
| **S01** | 青崖秋雨寒鸦 | 纯环境空镜 | 青苔瓦当、寒鸦、水洼 | 无参考（纯空镜） |
| **S02** | 推门檐下观风 | **沈砚·行山鸦青直裰**（背青竹箱） | 桐油纸伞、青竹勘舆箱 | `char_shenyan` + `turnaround_shenyan` + `props_surveyor_tools` |
| **S03** | 铅灰灵稻泥鳅 | 纯生态空镜 | 枯灵稻、灰泥鳅 | 无参考 |
| **S04** | 顾小舟雨中急报 | 沈砚（行山鸦青）+ 顾小舟（竹笠补丁褐短褐、破草鞋） | 桐油纸伞、空青竹扁担、编织竹笠 | `turnaround_shenyan` + `turnaround_guxiaozhou` + `props_surveyor_tools` |
| **S05** | 暗屋收拾箱子辞师 | **沈砚换装·室内解箱素衣** + 周伯温（藏青旧夹袄、羊毡） | **开箱青竹箱、黄铜试气灯、包铜罗盘、阳盐银针**、红泥炭盆 | `turnaround_shenyan_indoor` + `turnaround_zhoubowen` + `props_surveyor_tools` |
| **S06** | 荒坡井棚灰雾昏工 | 群像环境空镜 | 破油布井棚、草席霜斑矿工、灰雾井圈 | 无参考 |
| **S07** | 陈鹤年假笑试探 | 陈鹤年（黑绸软帽、玄色绸袍、鼠灰毛边马甲） | **两枚包浆黑铁核桃** | `char_chenhenian` + `turnaround_chenhenian` + `props_surveyor_tools` |
| **S08** | 洞察靴底云母岩粉 | 沈砚（行山鸦青）+ 陈鹤年（绸袍马甲） | 桐油纸伞、**厚底黑皂靴(沾银星黑云母粉)** | `turnaround_shenyan` + `turnaround_chenhenian` + `props_surveyor_tools` |
| **S09** | 脱袍垂篮入深井 | **沈砚换装·井下灰布短打**（脱外袍、挽袖、背竹箱） | **黄铜试气灯(橘黄泛青晕)**、柏木绞盘、粗麻绳、荆条吊篮 | `char_shenyan` + `turnaround_shenyan_well` + `props_surveyor_tools` |
| **S10** | 井壁盲眼岩螈枯苔 | 井壁生态特写 | 试气铜灯侧光、焦卷聚灵苔、盲眼岩螈 | `props_surveyor_tools` |
| **S11** | 井底银针验灰水 | 沈砚·**井下灰布短打** | **阳盐银针(三息发墨)**、黄铜试气灯、油黑灰水 | `char_shenyan` + `turnaround_shenyan_well` + `props_surveyor_tools` |
| **S12** | 照微初启青气倒吸 | 沈砚·**井下灰布短打**（眼角细血痕） | 虎口旧疤、照微淡青清气丝线与黑烟浊煞 | `char_shenyan` + `turnaround_shenyan_well` |
| **S13** | 冰水探缝撬玄铁楔 | 沈砚·**井下灰布短打**（右臂浸湿沾泥） | **一尺短铁钎、半截四棱古符玄铁楔(新断发亮碴)**、铜灯 | `char_shenyan` + `turnaround_shenyan_well` + `props_plot_artifacts` |
| **S14** | 冷静藏楔仰望井天 | 沈砚·**井下灰布短打**（藏油纸包入内袋） | **防潮油纸包、黑泥样竹筒**、粗麻绳吊篮 | `char_shenyan` + `turnaround_shenyan_well` + `props_plot_artifacts` |
| **S15** | 雨幕周旋阴冷盯背 | **沈砚换回·行山鸦青直裰**(背竹箱撑伞) + 陈鹤年 | **黑铁核桃(骤停掌心)**、桐油纸伞、背面青竹箱 | `turnaround_chenhenian` + `turnaround_shenyan` + `props_surveyor_tools` |
| **S16** | 矮屋亮楔老眼寒芒 | **沈砚换装·室内解箱素衣** + 周伯温（旧夹袄羊毡） | **矮桌四棱玄铁楔、红泥炭盆、黑陶药罐** | `turnaround_shenyan_indoor` + `turnaround_zhoubowen` + `props_plot_artifacts` |
| **S17** | 三十文旧账最后诀别 | 沈砚（室内素衣掖羊毡）+ 周伯温（旧夹袄） | **豁口粗瓷姜汤碗**、灰褐羊毡、炭盆、门边油纸伞 | `turnaround_shenyan_indoor` + `turnaround_zhoubowen` + `props_plot_artifacts` |
| **S18** | 焦纸夜风急奔推门 | **沈砚换回·鸦青外袍**(不背箱) | 桐油纸伞、怀中油纸药包、雨巷灯笼倒影 | `char_shenyan` + `turnaround_shenyan` + `props_surveyor_tools` |
| **S19** | 藤椅坐化无声三叩 | 沈砚（泥湿鸦青外袍跪青砖）+ 周伯温（坐化藤椅） | **满盆黑纸灰炭盆、桌上玄铁楔**、旧藤椅、滴水油纸伞 | `turnaround_shenyan` + `turnaround_zhoubowen` + `props_plot_artifacts` |
| **S20** | 炭灰残图秋雷映眸 | 沈砚（泥湿鸦青外袍、惨白秋雷半脸） | **火漆焦边残图(青崖→玄微主脉朱砂墨线)**、温热黑灰 | `char_shenyan` + `turnaround_shenyan` + `props_plot_artifacts` |

---

## 三、手动拖进 ComfyUI 网页的文件清单

1. 先把 `comfyui_input_ready/` 下已做好的 **8 张高清图**（4 人脸 + 4 常服三视图）复制进 `ComfyUI/input/`；
2. 拖入 `workflows_ui/01b_wardrobe_variant_turnaround_ui.json` 生成沈砚的 2 套换装三视图（井下短打 / 室内素衣）放入 `ComfyUI/input/`；
3. 拖入 `workflows_ui/01c_prop_sheet_flux_ui.json` 生成 2 张工具/剧情道具表放入 `ComfyUI/input/`；
4. 拖入 `workflows_ui/02_keyframe_kontext_lock_ui.json`（三路锁图：人脸 + 场景换装 + 场景道具）或 `workflows_ui/00_all_in_one_locked_char_to_2k_video_ui.json` 单画布出首帧 + 2K 视频；
5. 若需 ComfyUI 网页直出 **2K 60fps + 配音**，拖 `workflows_ui/03b_wan22_i2v_2k_60fps_rife_ui.json`（节点 21 `LoadAudio` 选好音频后按 `Ctrl+B` 启用）。

---

## 四、模型路径与分阶段抽卡命令速查

- **FLUX.1 Kontext Dev**：`diffusion_models/flux1-dev-kontext_fp8_scaled.safetensors`、`text_encoders/clip_l.safetensors`、`text_encoders/t5xxl_fp8_e4m3fn_scaled.safetensors`、`vae/ae.safetensors`
- **Wan 2.2 14B I2V + 2K 超分**：`diffusion_models/wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors`、`diffusion_models/wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors`、`text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors`、`vae/wan_2.1_vae.safetensors`、`upscale_models/RealESRGAN_x2plus.pth`
- **单独先抽换装三视图与道具表看效果**：
  ```bash
  python3 run_ch01_auto.py --server http://127.0.0.1:8188 --stage wardrobe_props
  ```
- **单独先试听 20 镜五角色中文配音**：
  ```bash
  python3 run_ch01_auto.py --stage audio
  ```


---

## 新增：唇语一致（Wan 2.2 S2V 14B）与逐句简体中文字幕

1. **按镜头自动区分开口唇语与闭口演技**：
   - **6 镜开口对白（`S04` 顾小舟、`S05` 周伯温、`S07` 陈鹤年、`S09` 沈砚、`S16` 周伯温、`S17` 周伯温）**：使用官方原生 `03c_wan22_s2v_lipsync_2k_ui.json`（或 60fps 版 `03d`），由配音音频经 `Wav2Vec2` 逐帧驱动嘴型、下颌与呼吸节奏，并在 Stage 5 强制 **0ms 零延迟对齐（禁用 `setpts` 拉伸）**。
   - **3 镜内心独白（`S03`、`S08`、`S14`）与 11 镜旁白**：自动走 `03a`/`03b`（Wan 2.2 I2V），负向词注入 `open mouth speaking, moving lips` 防止角色闭口内心戏乱张嘴穿帮。
   - 所需额外模型：
     - `ComfyUI/models/diffusion_models/wan2.2_s2v_14B_fp8_scaled.safetensors`
     - `ComfyUI/models/audio_encoders/wav2vec2_large_english_fp16.safetensors`
2. **61 条逐句对齐简体中文字幕（SRT + 2K 电影级 ASS）**：
   - 脚本默认在 Stage 2 用 `edge-tts` 实时捕获词级时间戳（`Sxx_timings.json`），Stage 5 自动导出 `kanshanji_ch01_2k60fps_zh_Hans.srt` 与 `kanshanji_ch01_2k60fps_zh_Hans.ass`，并**默认自动烧录**到最终 2K 60fps 竖屏成片（如需关闭烧录加 `--no-burn-subtitles`）。
