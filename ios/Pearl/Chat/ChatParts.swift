import SwiftUI

// A+ G7 (REDESIGN-14; Claude Design boards AP-Chat, G7-*, and since
// 2026-11-28 PR-Chat): the pieces every chat screen is made of, in the
// app's own colours. Her words in a neutral grey bubble on the right,
// Pearl's in plain 17 pt lines on the left, cards on the A+ card. Each is a
// small view of its own: the chat's bodies stay small on the stack
// (check_stack.py).

/// Her words (PR-02, ask.css `.you2`): right, the neutral `chip` grey, 18 pt
/// corners, ink, at most about four fifths of the width, 20 under the top.
struct ChatYou: View {
    let text: String

    var body: some View {
        Text(text)
            .font(Nacre.body).foregroundColor(Pearl.ink)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.horizontal, 14).padding(.vertical, 10)
            .background(RoundedRectangle(cornerRadius: 18, style: .continuous).fill(APlus.chip))
            .padding(.leading, 64)
            .frame(maxWidth: .infinity, alignment: .trailing)
            .padding(.top, 20)
            .accessibilityLabel("You: \(text)")
    }
}

/// Pearl's words: 17 on 24, ink, 4 in from the cards (G7: `pearl`).
struct ChatLine: View {
    let text: String
    var top: CGFloat = 14

    var body: some View {
        Text(text)
            .font(Nacre.body).foregroundColor(Pearl.ink)
            .lineSpacing(2)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 4).padding(.top, top)
    }
}

/// A small muted note: 13 pt (G7: `small`), "Skip forgets the split.".
struct ChatNote: View {
    let text: String
    var top: CGFloat = 12

    var body: some View {
        Text(text)
            .font(Nacre.footnote).foregroundColor(Pearl.muted)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 4).padding(.top, top)
    }
}

/// The error line: ⓘ and the words in `danger`, 15 pt (kit `errline`).
struct ChatErrorLine: View {
    let text: String

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: "exclamationmark.circle").font(.system(size: 16))
                .padding(.top, 1)
                .accessibilityHidden(true)
            Text(text).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .font(Nacre.subheadline).foregroundColor(Pearl.danger)
        .padding(.horizontal, 4).padding(.top, 12)
        .accessibilityElement(children: .combine)
    }
}

/// The nacre ring round a face: 44 pt, initials 15 (kit `ring sm`); 56 with 17.
struct ChatRing: View {
    let name: String
    var size: CGFloat = 44
    var trip = false

    var body: some View {
        Text(letters)
            .font(.custom("Figtree-Medium", size: size >= 56 ? 17 : 15))
            .foregroundColor(Pearl.ink)
            .frame(width: size, height: size)
            .background(Circle().fill(APlus.face))
            .overlay(Circle().strokeBorder(APlus.nacreRing, lineWidth: 1.2))
            .accessibilityHidden(true)
    }

    /// "MO" for Montréal: a trip's face is always two letters.
    private var letters: String {
        let words = name.split { !$0.isLetter && !$0.isNumber }
        if trip, words.count == 1, let w = words.first { return String(w.prefix(2)).uppercased() }
        return APFace.initials(name)
    }
}

/// G7-Chat's "working it out": three muted grey dots in a card-coloured
/// pill (PR-Chat), the note under them. The dots take turns (still with
/// Reduce Motion).
struct ChatWorking: View {
    @Environment(\.accessibilityReduceMotion) private var still

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            TimelineView(.periodic(from: .now, by: 0.35)) { context in
                let step = still ? 0 : Int(context.date.timeIntervalSinceReferenceDate / 0.35) % 3
                HStack(spacing: 5) {
                    ForEach(0..<3, id: \.self) { i in
                        Circle().fill(Pearl.muted)
                            .opacity([1, 0.6, 0.3][(i - step + 3) % 3])
                            .frame(width: 7, height: 7)
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 12)
                .background(RoundedRectangle(cornerRadius: 18, style: .continuous).fill(APlus.card))
            }
            .padding(.horizontal, 4).padding(.top, 14)
            ChatNote(text: ChatWords.working)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(ChatWords.working)
    }
}

/// One starter on PR-01 (kit `.row`): the app's standard disc, 17 ink, a
/// line under it when it has one, the chevron. At least 64 high.
struct ChatStarterRow: View {
    let symbol: String
    let title: String
    var sub: String? = nil

    var body: some View {
        HStack(spacing: 12) {
            APIcon(symbol: symbol)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(Nacre.body).foregroundColor(Pearl.ink)
                if let sub = sub {
                    Text(sub).font(Nacre.subheadline).foregroundColor(Pearl.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            ChatChevron()
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .frame(minHeight: 64)
        .contentShape(Rectangle())
    }
}

/// The row chevron: 8 × 14, muted.
struct ChatChevron: View {
    var body: some View {
        Image(systemName: "chevron.right").font(.system(size: 14, weight: .semibold))
            .foregroundColor(Pearl.muted)
            .accessibilityHidden(true)
    }
}

/// A key and its value in a card (kit `kv`): "Dining, October   $286".
struct ChatKeyValue: View {
    let key: String
    let value: String
    var tone: Color = Pearl.muted
    var strong = false

    var body: some View {
        HStack {
            Text(key).font(Nacre.body).foregroundColor(Pearl.ink).lineLimit(1)
            Spacer(minLength: 8)
            Text(value).font(strong ? Nacre.headline : Nacre.body).foregroundColor(tone)
                .monospacedDigit().pearlAmountFit()
        }
        .padding(.horizontal, 16)
        .frame(minHeight: 52)
        .accessibilityElement(children: .combine)
    }
}

/// The app's standard disc (A+ `.icon`, `APIcon`), rose or, for a removal,
/// danger. The trip pages use it too.
struct ChatIcon: View {
    let symbol: String
    var danger = false

    var body: some View {
        APIcon(symbol: symbol, tone: danger ? Pearl.danger : Pearl.action)
    }
}

/// A card with an icon, a title and a line (G7-Confirm's plan card).
struct ChatIconCard: View {
    let symbol: String
    let title: String
    var sub: String? = nil

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            APIcon(symbol: symbol)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(Nacre.headline).foregroundColor(Pearl.ink)
                    .fixedSize(horizontal: false, vertical: true)
                if let sub = sub {
                    Text(sub).font(Nacre.subheadline).foregroundColor(Pearl.muted)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 16).padding(.vertical, 14)
        .apCard()
        .padding(.top, 12)
        .accessibilityElement(children: .combine)
    }
}

/// A quiet link, centred under a card: "See it in Your plan".
struct ChatQuietLink: View {
    let title: String
    let action: () -> Void

    var body: some View {
        Button(title, action: action)
            .font(.custom("Figtree-Medium", size: 15, relativeTo: .subheadline))
            .foregroundColor(Pearl.link)
            .buttonStyle(.plain)
            .frame(maxWidth: .infinity, minHeight: 44)
            .contentShape(Rectangle())
            .padding(.top, -2)
    }
}

extension View {
    /// The chat's page: 16 at the sides, room at the bottom.
    func chatPage() -> some View {
        frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 16).padding(.bottom, 24)
    }
}
