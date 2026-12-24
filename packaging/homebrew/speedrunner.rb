# The formula of the anthonyGosme/homebrew-speedrunner tap: the release's
# static Linux binary, or its universal macOS one, as packaging/update.sh
# writes it.
class Speedrunner < Formula
  desc "Preloaded Python, Ruby, PHP and Node command-line tools, forked per call"
  homepage "https://github.com/anthonyGosme/speedrunner"
  version "1.2.3"
  license any_of: ["MIT", "Apache-2.0"]

  on_macos do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.3/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "1b9160bba13860f87851ebe3b87524296d48f5efba6553e7cf26dfb72bb1f834"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.3/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "1b9160bba13860f87851ebe3b87524296d48f5efba6553e7cf26dfb72bb1f834"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.3/speedrunner-x86_64-unknown-linux-musl.tar.gz"
      sha256 "bb894468d46ab47b2b9c98972f64efefa9360fd8f2d82837e6207de51a806481"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.3/speedrunner-aarch64-unknown-linux-musl.tar.gz"
      sha256 "aa54e9bdfb150ec7ccd6a7b0b6b020f2e95bd804749cd7c81550ced87aa45dac"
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
