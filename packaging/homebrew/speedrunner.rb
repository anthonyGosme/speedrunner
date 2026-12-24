# The formula of the anthonyGosme/homebrew-speedrunner tap: the release's
# static Linux binary, or its universal macOS one, as packaging/update.sh
# writes it.
class Speedrunner < Formula
  desc "Preloaded Python, Ruby, PHP and Node command-line tools, forked per call"
  homepage "https://github.com/anthonyGosme/speedrunner"
  version "1.2.2"
  license any_of: ["MIT", "Apache-2.0"]

  on_macos do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.2/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "b0d6866a2dffb4788ac1220e2bada38c2f5aa08adfbd2fb8088deba0cf19932e"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.2/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "b0d6866a2dffb4788ac1220e2bada38c2f5aa08adfbd2fb8088deba0cf19932e"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.2/speedrunner-x86_64-unknown-linux-musl.tar.gz"
      sha256 "9bf7d9d86261e97aac519037d45018e0a4e15080707fb303048ee8de9a598fe7"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.2/speedrunner-aarch64-unknown-linux-musl.tar.gz"
      sha256 "acb0ab31ec57fba1cfd681c47e675758e5febc434123ca8409d69a7e62b38216"
    end
  end

  def install
    bin.install "speedrunner"
    bin.install_symlink "speedrunner" => "srr"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/speedrunner --version")
    assert_match "speedrunner for zsh", shell_output("#{bin}/speedrunner init zsh")
  end
end
