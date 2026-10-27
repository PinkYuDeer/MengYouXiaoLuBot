# 小酒馆网页美术（已弃用演示）

> **已弃用：仅为演示（demo）。** 小酒馆网站不属于生产服务，不再维护或扩展，不要在生产服务器部署或对公网开放。身份只是用户自填的战网 ID，没有真实认证，任何人都可以冒用他人的战网 ID 操作房间。

布局、分层入口和轻微视差参考用户提供的“动物园里有什么”网站；没有复制其森林、云端或角色资产。当前页面使用紫金配色，已有席位使用低饱和独立彩色底。

两张原创背景由内置 imagegen 生成，已转换为同尺寸 WebP，共约 444 KiB。转换仅改变文件格式，不改变构图。原生成结果保留在本机 Codex 生成目录，不作为运行依赖。

## 室内背景

文件：`src/web/assets/tavern-hero.webp`

生成提示：

```text
Use case: stylized-concept
Asset type: wide website hero background for the Chinese Hearthstone Battlegrounds friends community 萌友小酒馆.
Primary request: an inviting, beautifully painted fantasy tavern interior, warm hearth and wooden card-playing tables, an original small inn where friends meet for card battles. No forest or cloudscape.
Scene: right side features a round wooden table set for a card game, ceramic mugs, a few cards, and a softly glowing stone fireplace; carved timber beams and a cozy innkeeper's counter in the background, a subtle deer-antler ornament above the hearth. No people.
Style: polished painterly fantasy game environment, rich natural wood textures, cinematic illustration, not a UI mockup and not photorealistic.
Composition: wide landscape 16:9, view from the doorway into the inn. Keep the left 45 percent calm and dark for website headline overlay. Focal table and hearth on right two thirds, a few warm lights in depth. Subject occupies full image, no framing border.
Palette: dark pine-green and charcoal shadows with warm amber, muted copper and candle-gold highlights, understated cream accents. Welcoming and calm, not a busy scene.
Constraints: absolutely no letters, text, logos, recognizable copyrighted game characters, UI elements, watermark, humans, animals, forest, or sky. This is a production-ready background, detailed right side and restrained dark left side.
```

## 前景双门

文件：`src/web/assets/tavern-doors.webp`

用户给出的酒馆门截图仅作风格参考。前景使用原创鹿角徽记，不直接使用官方螺旋标记；两个门扇用同一资产的左右半幅，随滚动分别绕外侧转轴打开。

生成提示：

```text
Use case: stylized-concept
Asset type: website foreground animation, closed pair of hinged fantasy tavern doors, which will be split down the center and animated open over a tavern interior.
Input image: the latest attached image of Hearthstone tavern doors is a style and composition reference only. Generate a new original door asset, not a screenshot or website mockup.
Primary request: rich hand-painted dark warm wood double doors, strictly frontal orthographic view, two equal symmetric flat rectangular door leaves meeting at the exact vertical center. Aged walnut and reddish brown timber boards with carved beveled borders and brass edge details, cozy amber light glowing along the thin center seam. A small circular brass ornament with an ORIGINAL simple deer-antler emblem at the top-center, not a game logo.
Composition: landscape 16:9, doors fill the full canvas, no exterior scenery or frame, equal-sized left and right leaves, door divider dead center and each leaf touches top/bottom edges. This will be overlaid at full browser viewport size; leave dark plain rectangular wood areas for readable web headline overlay.
Style: premium painterly fantasy-game wood texture, tactile and warm, clean symmetrical geometry, broad planks and subtle soft warm highlights, dark enough for cream lettering overlay.
Constraints: no written text, no watermark, no spiral trademark logo, no UI, no characters, no background room, no door handles near center cutting seam. Transparent background outside the door silhouette only; the door faces themselves must remain entirely opaque. No border or detached shadow outside doors.
```
