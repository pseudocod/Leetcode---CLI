# LeetCode solutions

Solved with `lc` (`lc.py`), a tiny stdlib-only LeetCode CLI.

```bash
lc login                  # paste LEETCODE_SESSION + csrftoken cookies (once)
lc pick 1                 # or: lc pick two-sum | lc pick daily | lc pick <url>
lc test                   # run the last-edited problem on its example tests
lc submit                 # submit it; if accepted and bound, commit + push
lc bind owner/repo        # link this folder to GitHub (add --create to make the repo)
```

Only the code between `# @lc code=start` and `# @lc code=end` is sent to LeetCode.
Edit the `# @lc testcases` block to change what `lc test` runs.
