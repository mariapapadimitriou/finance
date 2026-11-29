import SwiftUI

// The Quick sort card and its Skip / Yes circles, on their own so the Pearl
// tab's Tell Pearl proposals use the very same card (PR-03, PR-Chat,
// 2026-11-28) and never a copy of its look. QuickSortView.swift builds every
// Quick sort card from these; ChatCards.swift builds the chat's.

/// A+ kit `.qcard`: the overline in rose caps, the 56 pt ring, the name on
/// one line, the amount in Fraunces 40, a note under it when it has one, its
/// day and card, the question in Fraunces 24, then whatever the card adds.
struct QuickSortCardContent<Extra: View>: View {
    let over: String
    let name: String
    let amount: String
    var amountTone: Color = Pearl.moneyOut
    /// The Pearl tab's card: the amount counts up as the card rises in.
    var countsUp = false
    /// "Your share of $82.74".
    var note: String? = nil
    let line: String
    let question: String
    @ViewBuilder var extra: () -> Extra

    var body: some View {
        VStack(spacing: 0) {
            Text(over.uppercased())
                .font(.custom("Figtree-SemiBold", size: 12, relativeTo: .caption)).tracking(1.2)
                .foregroundColor(Pearl.action)
            CFRing(name: name, size: 56).padding(.top, 14)
            // QS-SAME: the name on one line, with an ellipsis.
            Text(name).font(Nacre.body).foregroundColor(Pearl.ink)
                .lineLimit(1).truncationMode(.tail).padding(.top, 10)
            QuickSortAmount(text: amount, tone: amountTone, countsUp: countsUp)
            if let note = note, !note.isEmpty {
                Text(note).font(Nacre.footnote).foregroundColor(Pearl.muted).lineLimit(1)
            }
            Text(line).font(Nacre.footnote).foregroundColor(Pearl.muted).lineLimit(1)
            Text(question)
                .font(QuickSortView.question).foregroundColor(Pearl.ink)
                .multilineTextAlignment(.center).lineLimit(2)
                .padding(.top, 14)
            extra()
        }
    }
}

/// The card's amount in Fraunces 40. PR-Chat's delight: on the Pearl tab it
/// counts up as the card rises in; with Reduce Motion it's there at once.
struct QuickSortAmount: View {
    let text: String
    let tone: Color
    /// Counts up from zero when it first shows (the chat's card).
    var countsUp = false
    var body: some View {
        CountUpFigure(text: text, font: .custom("Fraunces-SemiBold", size: 40, relativeTo: .largeTitle),
                      tracking: -0.8, countsUp: countsUp)
            .foregroundColor(tone).lineLimit(1).minimumScaleFactor(0.6)
    }
}

/// A figure that counts up from zero when it first shows (PR-Chat's
/// delight: the chat's card and its fact cards). With Reduce Motion, or
/// `countsUp` off, it's the figure at once. VoiceOver hears the figure.
struct CountUpFigure: View {
    let text: String
    let font: Font
    var tracking: CGFloat = 0
    var countsUp = true
    @Environment(\.accessibilityReduceMotion) private var still
    @State private var shown: Double = 1

    var body: some View {
        CountingText(fraction: shown, text: text, font: font, tracking: tracking)
            .accessibilityLabel(text)
            .onAppear {
                guard countsUp, !still else { return }
                shown = 0
                withAnimation(.easeOut(duration: 0.6)) { shown = 1 }
            }
    }

    /// "−$38.40" at `fraction` of the way: the same sign and symbol, the
    /// figure scaled, cents only when it has them; the whole text once there.
    static func part(of text: String, _ fraction: Double) -> String {
        guard fraction < 1 else { return text }
        let digits = text.filter { $0.isNumber || $0 == "." }
        guard let value = Double(digits) else { return text }
        let prefix = String(text.prefix { !$0.isNumber })
        let v = value * max(0, fraction)
        let shown = text.contains(".") ? Format.amount(v) : Format.whole(v)
        return prefix + shown.filter { $0.isNumber || $0 == "." || $0 == "," }
    }
}

/// The figure, redrawn at each step of the count (Animatable).
private struct CountingText: View, Animatable {
    var fraction: Double
    let text: String
    let font: Font
    let tracking: CGFloat

    var animatableData: Double {
        get { fraction }
        set { fraction = newValue }
    }

    var body: some View {
        Text(CountUpFigure.part(of: text, fraction)).font(font).tracking(tracking)
    }
}

/// The card itself: soft nacre, a pearly edge. In dark it is --surface-card
/// (T-93r dark, 1077:1478), so the ink text on it reads (TEST-01).
struct QuickSortCardFace: ViewModifier {
    /// AI-07 (G1-QuickMore): an unsure guess has the dashed rose edge.
    var dashed = false

    /// QS-SAME: every Quick sort card the same height, whatever it holds;
    /// nil (the chat's card, PR-03) is its own height.
    @Environment(\.quickSortCardHeight) private var height

    func body(content: Content) -> some View {
        // A+ kit `.qcard`, qs.css `.qcard.qfix`: the A+ card at radius 28,
        // 24 / 22 in, one fixed height with what it holds centred and
        // clipped, so it never grows.
        sized(content.padding(.vertical, 24).padding(.horizontal, 22))
            .apCard(radius: Pearl.radiusSort)
            .overlay {
                if dashed {
                    RoundedRectangle(cornerRadius: Pearl.radiusSort, style: .continuous)
                        .strokeBorder(Pearl.action, style: StrokeStyle(lineWidth: 1.5, dash: [5, 3]))
                }
            }
    }

    @ViewBuilder private func sized<V: View>(_ v: V) -> some View {
        if let height = height {
            v.frame(maxWidth: .infinity, maxHeight: .infinity).frame(height: height).clipped()
        } else {
            v.frame(maxWidth: .infinity)
        }
    }
}

/// QS-SAME: the one height every Quick sort card takes.
private struct QuickSortCardHeight: EnvironmentKey {
    static let defaultValue: CGFloat? = 420
}

extension EnvironmentValues {
    var quickSortCardHeight: CGFloat? {
        get { self[QuickSortCardHeight.self] }
        set { self[QuickSortCardHeight.self] = newValue }
    }
}

/// QS-SAME (G1-QuickSame, qs.css `.qbtns`): the pre-A+ `roundButton`,
/// restyled in A+ tokens: a 56 pt circle (`card` with its line for Skip and
/// No, `action` for Yes), a 22 pt icon, its word under it (13 medium,
/// `action` under Yes). The whole column answers the tap: at least 56 × 44.
struct QuickSortRoundButton: View {
    let symbol: String
    let label: String
    let filled: Bool
    let action: () -> Void
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: symbol)
                    .font(.system(size: 22, weight: .semibold))
                    .foregroundColor(filled ? Pearl.onAction : Pearl.ink)
                    .frame(width: QuickSortView.circle, height: QuickSortView.circle)
                    .background(Circle().fill(filled ? Pearl.action
                                              : scheme == .dark ? Pearl.card : Color.white.opacity(0.9)))
                    .overlay(Circle().strokeBorder(!filled && scheme == .dark ? Pearl.border : .clear, lineWidth: 1))
                    .shadow(color: (filled ? Pearl.action.opacity(0.30) : Color.black.opacity(scheme == .dark ? 0.25 : 0.10)),
                            radius: filled ? 10 : 8, y: 4)
                Text(label).font(.custom("Figtree-Medium", size: 13, relativeTo: .footnote))
                    .foregroundColor(filled ? Pearl.action : Pearl.ink)
            }
            .frame(minWidth: 68, minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(label)
        .accessibilityAddTraits(.isButton)
    }
}
