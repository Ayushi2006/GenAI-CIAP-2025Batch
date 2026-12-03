
# GenAI CIA Project – Submission Guidelines

All students must upload their completed GenAI projects to the common GitHub repository by following the steps below.

**Repository:** [GenAI-CIAP-2025Batch](https://github.com/kamathn-blr/GenAI-CIAP-2025Batch)

## Submission Steps 

### 1. Fork the Repository
- Open the common repository.
- Click **Fork** and create a fork under your GitHub account.

### 2. Clone Your Fork

```bash
git clone https://github.com/<your-username>/GenAI-CIAP-2025Batch.git 
cd GenAI-CIAP-2025Batch
```

### 3. Create a Branch Using Your USN

```bash
git checkout -b YOUR_USN
```

### 4. Create Your Project Folder

```bash
mkdir YOUR_USN
```

Place your complete project inside this folder.

### 5. Commit and Push

```bash
git add .
git commit -m "Add GenAI project - YOUR_USN"
git push -u origin YOUR_USN
```

### 6. Raise a Pull Request
- Open your forked repository on GitHub.
- Click **Compare & pull request**.
- Select the original repository as the base repository.
- Set the base branch to `main`.
- Ensure your USN branch is selected as the compare branch.
- Click **Create Pull Request**.

## Important Instructions

- Branch name and project folder name must exactly match your USN.
- Upload the complete project with source code and documentation.
- Include `README.md` and `requirements.txt` wherever applicable.
- Do not upload API keys, passwords, credentials, or `.env` files.
- Ensure your project runs successfully before submission.

**All Pull Requests will be reviewed and merged after verification.**
