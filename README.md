# Stockroom

Turn the warehouse's "sold out / back in stock" message into Shopify updates in one go.

Paste the list (or upload a CSV). Stockroom matches each line to your products and shows a preview. Nothing changes in your shop until you press **Apply** and confirm. Every run is saved, so you can **Undo** it.

Runs on your own computer at http://127.0.0.1:8767. It needs only Python 3, nothing to install.

## 1. Create your Admin API token (one time, about 5 minutes)

1. In Shopify admin go to **Settings → Apps and sales channels → Develop apps**. If you see "Allow custom app development", click it and confirm.
2. Click **Create an app** and name it `Stockroom`.
3. Open **Configuration → Admin API integration → Configure** and tick these scopes:
   - `read_products`, `write_products`
   - `read_inventory`, `write_inventory`
   - `read_locations`
4. Save, then click **Install app**.
5. Under **API credentials**, reveal the **Admin API access token** (starts with `shpat_`). Shopify shows it once, so copy it now.

Want to try it safely first? Tick only the three `read_` scopes. You can sync, match and preview everything, and Apply will just fail with a permissions message. Add the `write_` scopes when you're happy.

**Keep the token private.** Anyone who has it can change your products. Stockroom saves it in `workspace/config.json` on your computer only, readable by your user account only. Never send it to anyone or commit it to GitHub (the included `.gitignore` already skips `workspace/`).

## 2. Run it

- **Mac:** double-click `start-mac.command` (first time: right-click → Open).
- **Windows:** double-click `start-windows.bat`.
- **Or:** `python3 app.py`

Your browser opens Stockroom. In **Settings**, enter your `.myshopify.com` address and the token, then press **Save and test**. Pick your stock location, then press **Sync products**.

## 3. Use it

1. Paste the warehouse message, e.g.
   ```
   Cola Bottles - sold out
   Fizzy Blue Raspberry Bottles back in stock x40
   Strawberry Pencils OOS
   ```
   Words like *sold out, OOS, out of stock* mark a sold-out line. Words like *back in, restock, in stock* mark a restock. Numbers like `x40`, `qty 40`, `(40)` or `40 bags` become the new stock. Lines with no keyword follow the "Lines with no keyword are" switch.
   A CSV with columns like `sku, title, status, qty` works too.
2. Press **Match products**. Check the preview:
   - Confident matches are ticked. One line can tick several products, e.g. the sweet in the mix builder **and** its "Just …" bag.
   - Click the coloured tag to switch between Sold out / Back in / Skip.
   - Use **+ add another product** for anything missed.
3. Choose what happens:
   - **Sold out:** set to draft (hidden from the shop and the builder), stock to 0, or both.
   - **Back in stock:** set to active, and optionally set the stock number.
4. Press **Apply**, read the confirmation line, then press **Yes, apply**.
5. Changed your mind? **History → Undo** puts status and stock back to how they were before that run.

## Good to know

- Re-sync after adding or renaming products in Shopify.
- Stock numbers change at the one location you pick in Settings. Products that don't track stock are skipped for stock changes.
- Undo restores the numbers from before the run. If an order came in between, check that product's stock afterwards.
- Shopify's API version is set to `2026-10`. If Shopify retires it, change it in Settings.

## How it works (for the portfolio)

- Python standard-library web server (`http.server`), bound to `127.0.0.1` only. No frameworks, no dependencies.
- Shopify **Admin GraphQL API**: cursor-paginated product sync, `productUpdate` for status, `inventorySetQuantities` for stock, automatic retry when Shopify throttles.
- Matching: SKU first, then fuzzy title matching (token overlap + `difflib` similarity, with sweet-specific noise words removed), with a confidence cut-off so near-misses become suggestions, not changes.
- Safety: preview-before-write, an explicit confirm step, a JSON log of before/after values for every run, and one-click undo.
- Vanilla HTML/CSS/JS front end, responsive down to phone width.
