# The formula of the anthonyGosme/homebrew-speedrunner tap: the release's
# static Linux binary, or its universal macOS one, as packaging/update.sh
# writes it.
class Speedrunner < Formula
  desc "Preloaded Python, Ruby, PHP and Node command-line tools, forked per call"
  homepage "https://github.com/anthonyGosme/speedrunner"
  version "1.2.1"
  license any_of: ["MIT", "Apache-2.0"]

  on_macos do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.1/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "cc312868b93fb2d6711a5fae7d9b2a4fd105d303b5ef19346511366bc53d292d"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.1/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "cc312868b93fb2d6711a5fae7d9b2a4fd105d303b5ef19346511366bc53d292d"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.1/speedrunner-x86_64-unknown-linux-musl.tar.gz"
      sha256 "c71afd810dd89073dd75a7c52f6acb0a2ad0e7cb4d57bf17743284c9df741ad0"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.1/speedrunner-aarch64-unknown-linux-musl.tar.gz"
      sha256 "2182c49eeee6da403bb43fd10f4979397ff511eef1635e65600090d552de99ff"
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
