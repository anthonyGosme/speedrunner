# The formula of the anthonyGosme/homebrew-speedrunner tap: the release's
# static Linux binary, or its universal macOS one, as packaging/update.sh
# writes it.
class Speedrunner < Formula
  desc "Preloaded Python, Ruby, PHP and Node command-line tools, forked per call"
  homepage "https://github.com/anthonyGosme/speedrunner"
  version "1.1.1"
  license any_of: ["MIT", "Apache-2.0"]

  on_macos do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.1.1/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "6c724e21a30240fa53593c4bd19665f484e2396f23700eeaafd47698f71a31eb"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.1.1/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "6c724e21a30240fa53593c4bd19665f484e2396f23700eeaafd47698f71a31eb"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.1.1/speedrunner-x86_64-unknown-linux-musl.tar.gz"
      sha256 "f8ddeeca68a275d7ee49365236da5727a8653c07add8cabdd78198d6a4ea9670"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.1.1/speedrunner-aarch64-unknown-linux-musl.tar.gz"
      sha256 "e4bf6ac1038c4f4360ae1b0ca0b253f0242ebd535e074a6ff99662b6ba4ffbbb"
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
