#!/bin/bash
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "🚀 Starting the Mac setup..."

# Homebrew
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
eval "$(/opt/homebrew/bin/brew shellenv zsh)"

# CLI Tools
echo "📦 Installing CLI tools..."
brew install kubectl helm ruff terraform awscli k9s kubectx stern kind git watch

# GUI Apps
echo "🖥️ Installing apps..."
brew install --cask docker visual-studio-code

# Python PATH
echo 'export PATH="/opt/homebrew/opt/python@3.13/bin:$PATH"' >> ~/.zprofile

# VS Code Extensions
echo "🔧 Installing VS Code extensions..."
code --install-extension ms-kubernetes-tools.vscode-kubernetes-tools
code --install-extension ms-azuretools.vscode-docker
code --install-extension hashicorp.terraform
code --install-extension redhat.vscode-yaml
code --install-extension redhat.vscode-openshift-connector

# "ai": one command for everything (ai help), the old names as aliases, tab completion
mkdir -p ~/.local/bin && ln -sf "$REPO/scripts/ai.py" ~/.local/bin/ai
grep -q 'scripts/completion/ai.zsh' ~/.zshrc 2>/dev/null || python3 "$REPO/scripts/ai.py" __aliases >> ~/.zshrc

# checks before every git push (tests + lint), see scripts/git-hooks/pre-push
git -C "$REPO" config core.hooksPath scripts/git-hooks

echo "✅ Done! Start Docker Desktop and enable Kubernetes."
