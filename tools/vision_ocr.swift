// Local image-only worker. Python supplies the frame order and independently records timestamps and hashes.
import Foundation
import Vision

struct Line: Encodable {
    let text: String
    let confidence: Float
}

struct Frame: Encodable {
    let image: String
    let lines: [Line]
    let error: String?
}

struct Settings: Encodable {
    let recognition_level = "accurate"
    let languages = ["en-US"]
    let language_correction = false
}

struct Report: Encodable {
    let engine = "Apple Vision"
    let revision: Int
    let settings: Settings
    let frames: [Frame]
}

let settings = Settings()
let revision = VNRecognizeTextRequest.defaultRevision
let frames: [Frame] = CommandLine.arguments.dropFirst().map { filename in
    autoreleasepool {
        let url = URL(fileURLWithPath: filename)
        let request = VNRecognizeTextRequest()
        request.revision = revision
        request.recognitionLevel = .accurate
        request.recognitionLanguages = settings.languages
        request.usesLanguageCorrection = settings.language_correction
        do {
            try VNImageRequestHandler(url: url).perform([request])
            let lines = (request.results ?? []).compactMap { observation -> Line? in
                guard let best = observation.topCandidates(1).first else { return nil }
                return Line(text: best.string, confidence: best.confidence)
            }
            return Frame(image: url.lastPathComponent, lines: lines, error: nil)
        } catch {
            return Frame(image: url.lastPathComponent, lines: [], error: "Vision could not read this image.")
        }
    }
}
let report = Report(revision: revision, settings: settings, frames: frames)
FileHandle.standardOutput.write(try JSONEncoder().encode(report))
