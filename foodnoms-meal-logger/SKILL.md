---
name: foodnoms-meal-logger
description: Log meals sent in Discord (photo, text, or restaurant item) to FoodNoms using Claude Haiku and time-of-day meal routing.
version: 1.0.0
metadata:
  hermes:
    category: health
    tags: [foodnoms, nutrition, discord, mcp, meal-logging]
    requires_tools: [foodnoms]
    model:
      provider: anthropic
      model: claude-haiku-5-5
    config:
      timezone: "Local timezone for meal-time mapping (e.g. America/Denver, America/New_York)"
---

# FoodNoms Meal Logger (Discord → Claude Haiku → FoodNoms)

Log meals sent in Discord to FoodNoms via the `foodnoms` MCP server. Handles three input types—meal photos, free-text descriptions, and restaurant items—using Claude Haiku 5.5 for native vision and portion/ingredient reasoning, FoodNoms MCP for authoritative calorie/macro lookups, and local time of day to assign the right meal slot.

## Prerequisites
- **FoodNoms MCP** connected and authenticated (`hermes mcp add foodnoms --url https://mcp.foodnoms.com/mcp --auth oauth` and `hermes mcp login foodnoms`).
- **Claude Haiku 5.5** configured in Hermes (`anthropic` / `claude-haiku-5-5`, or `openrouter` / `anthropic/claude-haiku-5.5`). Because Haiku 5.5 supports native vision, no separate auxiliary vision model is required.

If `foodnoms` MCP tools are unavailable or return an auth error, stop and instruct the user to run `hermes mcp login foodnoms` and `/reload-mcp`.

---

## Workflow

Follow these steps in order whenever a user shares what they ate in Discord (photo, text, or restaurant order).

### Step 1: Ingest & Classify Input
Identify which input mode(s) the Discord message contains (a message may combine a photo + text caption):

1. **Photo / Picture**
   - Inspect the attached Discord image(s) directly using Claude Haiku's native vision (only fall back to `vision_analyze` if the active session is overridden with a text-only model) and identify:
     - Every distinct food and drink item visible
     - Preparation method (grilled, fried, sautéed, steamed, raw, breaded)
     - Visible sauces, dressings, oils, butter, cheese, toppings, or condiments
     - Portion size cues (plate/bowl size, utensils, cup size, packaging/nutrition label, fraction eaten)
     - Any visible restaurant logo, wrapper, or brand name
   - Combine the visual inspection with any accompanying Discord caption (e.g., *"only ate half"*, *"oat milk"*, *"from Cava"*).

2. **Text Description**
   - Parse every item, quantity, unit, preparation method, and modifier (e.g., *"2 scrambled eggs in butter, 1 slice sourdough toast, black coffee"*).
   - If the user references a habit or past meal (e.g., *"my usual coffee"*, *"same lunch as yesterday"*), query FoodNoms recent logs and personal library first.

3. **Restaurant Item + Restaurant Name**
   - Preserve the exact chain/restaurant name, menu item name, size, and customizations/substitutions (e.g., *"Chipotle chicken bowl, white rice, black beans, pico, cheese, no sour cream, half guac"*).

---

### Step 2: Reason Through Decomposition, Portions & Confidence
Before calling any FoodNoms write tools, reason through the meal carefully to produce a structured logging plan:

1. **Decompose into loggable items:**
   - Split composite meals into discrete FoodNoms-searchable items (entree, sides, drink, add-ons).
   - For chain restaurant items that exist as a single menu entry (e.g., *Chick-fil-A Spicy Chicken Sandwich*), keep the base menu item intact and only separate explicit add-ons/sides/sauces so you do not double-count ingredients.
   - For homemade/unbranded meals, account for likely cooking fats, sauces, and dressings if visible or implied.
2. **Estimate realistic portions:**
   - Normalize quantities to clear units (`g`, `oz`, `cup`, `tbsp`, `serving`, `piece`, or fractional multiplier like `0.5`).
   - Apply any user modifier (*"ate half"*, *"shared with a friend"*, *"double meat"*).
3. **Resolve target date, time, and meal slot:**
   - Use the user's explicit meal/time override if stated (e.g., *"for breakfast"*, *"ate at 1:30pm"*, *"yesterday's dinner"*).
   - Otherwise, convert the current/Discord message timestamp to the user's local timezone (check `skills.config.timezone`, system time, or recent FoodNoms log timestamps) and map using this table:
     - **05:00 – 10:59** → `Breakfast`
     - **11:00 – 14:59** → `Lunch`
     - **15:00 – 16:59** → `Snack`
     - **17:00 – 20:59** → `Dinner`
     - **21:00 – 04:59** → `Snack`
4. **Assign confidence (`HIGH` vs `MEDIUM`/`LOW`):**
   - **`HIGH`**:
     - Named chain/restaurant item with clear customizations that matches a FoodNoms database entry (or verified official nutrition data)
     - Packaged/branded item with explicit serving count or readable nutrition label
     - Clear text description with explicit quantities/measurements
     - Exact match to a saved food, recipe, or recent "usual" item in the user's FoodNoms library
   - **`MEDIUM` / `LOW`**:
     - Photos with ambiguous portion sizes, unclear fillings/sauces/oils, stacked/mixed bowls, or unidentifiable items
     - Vague text descriptions (*"some pasta"*, *"a big salad"*, *"leftover curry"*)
     - Local/independent restaurant dishes with no database entry where calories are rough estimates

---

### Step 3: Fetch Calorie & Macro Estimates from FoodNoms MCP
Always ground calorie and macro figures in FoodNoms rather than guessing from memory:

1. **Check personal library / recent logs first** for recurring foods, custom recipes, or *"my usual"* requests.
2. **Search FoodNoms database** for each decomposed item:
   - For restaurant items, query `"<Restaurant Name> <Item Name>"` first.
   - Prefer verified/branded FoodNoms entries and USDA generic entries over noisy user-submitted entries with implausible macros.
3. **Match serving units:** Convert your reasoned portion estimate into the FoodNoms item's serving size/multiplier (e.g., `1.5 servings` or `180 g`).
4. **Fallback when no exact match exists:**
   - For chain restaurants missing from FoodNoms search, search individual components in FoodNoms or verify official restaurant nutrition via web search if available, then prepare a custom/quick-add entry clearly marked as an estimate.
   - Downgrade confidence to `MEDIUM`/`LOW` whenever you must fall back to a rough estimate.

---

### Step 4: Log or Confirm (Confidence-Gated Policy)

#### If Confidence is `HIGH` → Auto-Log Immediately
1. Call the FoodNoms MCP logging tool(s) to record each item under the resolved **meal slot** (`Breakfast`, `Lunch`, `Dinner`, or `Snack`) and **date/time**.
2. Query today's FoodNoms daily summary/goal progress so you can include a compact running total.
3. Reply in Discord with a clean, mobile-friendly confirmation.

#### If Confidence is `MEDIUM` or `LOW` → Confirm Before Logging
1. **Do not write to FoodNoms yet.**
2. Reply in Discord with the proposed breakdown (items, estimated portions, FoodNoms-backed calories & macros, and target meal slot).
3. Ask at most 1–2 short, concrete clarifying questions targeting the biggest calorie uncertainty (e.g., oil/sauce, portion size, rice/protein type).
4. Invite the user to reply `yes` / `log it` to log as-is, or reply with adjustments. Once confirmed or adjusted, log to FoodNoms and reply with the final confirmation.

---

### Step 5: Handle Follow-Up Edits & Undo
When the user replies to a logged meal in Discord:
- **Undo / Delete** (*"undo"*, *"delete that"*, *"never mind"*): Revert/remove the entry via FoodNoms MCP and confirm removal.
- **Adjustments** (*"actually ate half"*, *"make that dinner"*, *"add a Diet Coke"*, *"swap white rice for brown"*): Update or replace the existing FoodNoms entry (never double-log the whole meal) and reply with the updated totals.

---

## Discord Response Format
Keep Discord messages concise and easy to read on mobile. Avoid wide Markdown tables.

### Auto-Logged Example (`HIGH` confidence)
```markdown
Logged to **Lunch** (12:40 PM):
- **Chipotle Chicken Bowl** (white rice, black beans, fajita veggies, pico, cheese) — **740 kcal** (52g P · 71g C · 25g F)
- **Guacamole (half portion)** — **115 kcal** (1g P · 4g C · 11g F)

**Meal Total:** 855 kcal · 53g P · 75g C · 36g F
**Today:** 1,420 / 2,200 kcal · 118g / 170g P
_Reply with any tweaks or say `undo` to remove._
```

### Needs Confirmation Example (`MEDIUM`/`LOW` confidence)
```markdown
Before I log this to **Dinner** (7:15 PM), please confirm my estimate:
- **Grilled Salmon** (~6 oz) — **350 kcal** (38g P · 0g C · 21g F)
- **Garlic Mashed Potatoes** (~1 cup) — **240 kcal** (4g P · 35g C · 9g F)
- **Roasted Asparagus w/ Olive Oil** (~1 cup + 1 tsp oil) — **70 kcal** (3g P · 5g C · 5g F)

**Estimated Total:** 660 kcal · 45g P · 40g C · 35g F

Quick check: was there butter/cream sauce on the salmon, and did you finish the whole plate? Reply **yes** to log as-is or send any tweaks.
```

---

## Guardrails
- **Never fabricate FoodNoms entries:** Always query FoodNoms MCP for nutrition data first; explicitly label any fallback estimates.
- **Never expose internal chain-of-thought or raw tool JSON** in Discord replies.
- **Never double-log** when handling a confirmation or edit—update or undo the prior entry instead.
- **Respect explicit user intent:** If the user says *"just estimate, don't log"*, return the breakdown without writing to FoodNoms.
