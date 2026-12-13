name: night-chart-watch

on:
  workflow_dispatch:
    inputs:
      mode:
        description: "watch = wait for the chart all night, check = only test the login"
        default: "watch"
  schedule:
    - cron: "17 * * * *"   # backup: start a watcher every hour if none is running

permissions:
  contents: write   # lets the agent commit report.json
  actions: write    # lets a finished run start the next one

concurrency:
  group: night-chart
  cancel-in-progress: false

jobs:
  watch:
    runs-on: ubuntu-latest
    timeout-minutes: 355
    steps:
      - uses: actions/checkout@v4

      - name: Stop if already solved
        id: done
        run: if [ -f DONE ]; then echo "done=1" >> "$GITHUB_OUTPUT"; echo "Already solved."; fi

      - uses: actions/setup-python@v5
        if: steps.done.outputs.done != '1'
        with:
          python-version: "3.12"

      - name: Install Playwright + Chromium
        if: steps.done.outputs.done != '1'
        run: |
          pip install -q playwright
          python -m playwright install --with-deps chromium

      - name: Run the agent
        if: steps.done.outputs.done != '1'
        env:
          GA6_URL: ${{ secrets.GA6_URL }}
          LOGIN_STATE_B64: ${{ secrets.LOGIN_STATE_B64 }}
          AIPIPE_TOKEN: ${{ secrets.AIPIPE_TOKEN }}
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          MODE: ${{ inputs.mode || 'watch' }}
          RUN_MINUTES: "340"
          POLL_SECONDS: "30"
        run: |
          git config user.name "night-chart-agent"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          python agent.py

      - name: Tell Telegram if this run failed
        if: failure()
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
        run: |
          if [ -n "$TELEGRAM_BOT_TOKEN" ] && [ -n "$TELEGRAM_CHAT_ID" ]; then
            curl -s -o /dev/null "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
              --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
              --data-urlencode "text=❌ GA6 chart robot #${{ github.run_number }} FAILED. Open: ${RUN_URL}"
          fi

      - name: Hand over to a fresh run
        if: success() && steps.done.outputs.done != '1' && (inputs.mode || 'watch') == 'watch'
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          git pull -q || true
          if [ ! -f DONE ]; then gh workflow run night-watch.yml -f mode=watch; fi
