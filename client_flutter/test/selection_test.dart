import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/models.dart';

void main() {
  final item = ExtractedMedia.fromJson({
    'variants': [
      {'id': 'hd', 'download_url': 'hd', 'format': 'webm'},
      {'id': 'sd', 'download_url': 'sd'},
      {'id': 'aac', 'is_audio_only': true, 'format': 'm4a', 'download_url': 'aac'},
    ],
    'audio_extract_url': 'mp3',
  });

  test('manual selection wins, MP3 is distinct from the audio stream', () {
    expect(item.selectedOutput('best', 1)?.url, 'sd');
    expect(item.selectedOutput('audio', null)?.url, 'mp3');
    expect(item.selectedOutput('audio', 2)?.url, 'aac');
    expect(item.selectedOutput('audio', 99)?.url, 'mp3');
    expect(item.isWholeOutput('hd'), isTrue);
    expect(item.isWholeOutput('aac'), isFalse);
    expect(item.isWholeOutput('mp3'), isFalse);
    expect(item.isWholeOutput('hd', customJob: true), isFalse);
    expect(ExtractedMedia.fromJson({'variants': [{'download_url': 'v'}]})
        .selectedOutput('audio', null), isNull);
  });

  test('clearing finished tasks never drops active or paused work', () {
    final media = ExtractedMedia.fromJson({'is_completed': true});
    expect(media.canClearHistory, isTrue);
    media.isPaused = true;
    expect(media.canClearHistory, isFalse);
    media.isPaused = false;
    media.isQueued = true;
    expect(media.canClearHistory, isFalse);
    media.isQueued = false;
    media.isDownloading = true;
    expect(media.canClearHistory, isFalse);
  });
}
