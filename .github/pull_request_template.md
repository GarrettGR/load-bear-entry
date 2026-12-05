## Submission

- Folder: `submissions/<language>-<framework>-<github-username>/`
- Language, framework, SQLite driver:
- Serving: behind Nginx, or direct on :80 (for direct, add a `serving` file containing `direct`)

## Checklist

- [ ] This PR only changes files inside my folder under `submissions/`
- [ ] `bash test/run.sh submissions/<my-folder>` passes locally
- [ ] `install.sh`, `build.sh`, `start.sh`, `README.md` and `.gitignore` are there
- [ ] Dependencies are pinned and nothing prebuilt is committed
- [ ] WAL with `synchronous=NORMAL` or stronger, and no in-memory database
- [ ] Any caching I do can never return stale data (or I don't cache)
- [ ] No hard-coded responses, and nothing special-cased for the seed data, the tests or the load test
- [ ] I'm fine with this being MIT-licensed

## Notes for the judges

<!-- What you optimized, trade-offs, anything that might look odd but is intentional. -->
