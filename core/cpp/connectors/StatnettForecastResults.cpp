#include "StatnettClient.hpp"

#include <QDateTime>
#include <QDebug>
#include <QJsonArray>
#include <QJsonValue>
#include <QMap>
#include <QSet>
#include <QStringList>
#include <QVariantMap>
#include <cmath>
#include <limits>

namespace {
QString utcNow()
{
    return QDateTime::currentDateTimeUtc().toString(Qt::ISODateWithMs);
}

struct ParsedForecastSeries {
    bool valid = true;
    QString error;
    QVariantList records;
    QSet<QString> timestamps;
    QMap<QString, double> firstPrices;
    QString firstTimestamp;
};

ParsedForecastSeries parseForecastSeries(const QJsonArray& input, const QString& label)
{
    ParsedForecastSeries parsed;
    if (input.isEmpty())
        return parsed;

    const QSet<QString> expectedAreas{
        QStringLiteral("NO1"), QStringLiteral("NO2"), QStringLiteral("NO3"),
        QStringLiteral("NO4"), QStringLiteral("NO5")
    };
    QMap<QString, QSet<QString>> areasByTimestamp;
    for (const QJsonValue& value : input) {
        if (!value.isObject()) {
            parsed.valid = false;
            parsed.error = label + QStringLiteral(" contains a non-object price record.");
            return parsed;
        }
        const QJsonObject record = value.toObject();
        const QString area = record.value(QStringLiteral("area")).toString();
        const QString timestamp = record.value(QStringLiteral("timestamp")).toString();
        const double price = record.value(QStringLiteral("price_eur_mwh")).toDouble(
            std::numeric_limits<double>::quiet_NaN());
        if (!expectedAreas.contains(area) || timestamp.isEmpty() || !std::isfinite(price)) {
            parsed.valid = false;
            parsed.error = label + QStringLiteral(" contains an invalid area, timestamp or price.");
            return parsed;
        }

        QDateTime timestampValue = QDateTime::fromString(timestamp, Qt::ISODateWithMs);
        if (!timestampValue.isValid())
            timestampValue = QDateTime::fromString(timestamp, Qt::ISODate);
        if (!timestampValue.isValid() || timestampValue.timeSpec() == Qt::LocalTime) {
            parsed.valid = false;
            parsed.error = label + QStringLiteral(" timestamps must include an explicit timezone.");
            return parsed;
        }
        const QDateTime timestampUtc = timestampValue.toUTC();
        const QString timestampKey = timestampUtc.toString(Qt::ISODateWithMs);
        if (areasByTimestamp[timestampKey].contains(area)) {
            parsed.valid = false;
            parsed.error = label + QStringLiteral(" contains duplicate area/MTU records.");
            return parsed;
        }
        areasByTimestamp[timestampKey].insert(area);
        parsed.timestamps.insert(timestampKey);
        if (parsed.firstTimestamp.isEmpty() || timestampUtc < QDateTime::fromString(parsed.firstTimestamp, Qt::ISODateWithMs))
            parsed.firstTimestamp = timestampKey;

        QVariantMap normalized = record.toVariantMap();
        normalized.insert(QStringLiteral("timestamp_utc"), timestampKey);
        normalized.insert(QStringLiteral("timestamp_ms"), timestampUtc.toMSecsSinceEpoch());
        parsed.records.append(normalized);
        parsed.firstPrices.insert(area, price);
    }

    for (auto it = areasByTimestamp.cbegin(); it != areasByTimestamp.cend(); ++it) {
        if (it.value() != expectedAreas) {
            parsed.valid = false;
            parsed.error = label + QStringLiteral(" must contain exactly five unique Norwegian zone prices per MTU.");
            return parsed;
        }
    }
    parsed.firstPrices.clear();
    for (const QJsonValue& value : input) {
        const QJsonObject record = value.toObject();
        QDateTime timestampValue = QDateTime::fromString(record.value(QStringLiteral("timestamp")).toString(), Qt::ISODateWithMs);
        if (!timestampValue.isValid())
            timestampValue = QDateTime::fromString(record.value(QStringLiteral("timestamp")).toString(), Qt::ISODate);
        if (timestampValue.toUTC().toString(Qt::ISODateWithMs) == parsed.firstTimestamp)
            parsed.firstPrices.insert(record.value(QStringLiteral("area")).toString(),
                                      record.value(QStringLiteral("price_eur_mwh")).toDouble());
    }
    return parsed;
}
}

void StatnettClient::acceptDayAheadForecastResult(const QJsonObject& result, const QString& scenarioId)
{
    const QJsonObject modelRecords = result.value(QStringLiteral("model_price_records")).toObject();
    const QJsonArray recordsA = modelRecords.value(QStringLiteral("A")).toArray();
    const QJsonArray recordsB = modelRecords.value(QStringLiteral("B")).toArray();
    if (result.value(QStringLiteral("interval_count")).toInt() < 1 || (recordsA.isEmpty() && recordsB.isEmpty())) {
        emit fetchError(QStringLiteral("Day-ahead %1 calculation returned no modelled price records.")
            .arg(m_currentDayAheadMode.toLower()));
        emit modelRunError(QStringLiteral("Ingen modellpriser: verken A eller B leverte gyldige kvarter (status %1).")
            .arg(result.value(QStringLiteral("status")).toString()));
        return;
    }

    const ParsedForecastSeries seriesA = parseForecastSeries(recordsA, QStringLiteral("Approach A"));
    const ParsedForecastSeries seriesB = parseForecastSeries(recordsB, QStringLiteral("Approach B"));
    if (!seriesA.valid || !seriesB.valid) {
        emit fetchError(!seriesA.valid ? seriesA.error : seriesB.error);
        emit modelRunError(!seriesA.valid ? seriesA.error : seriesB.error);
        return;
    }

    const bool useBFirst = !recordsB.isEmpty()
        && (recordsA.isEmpty() || seriesB.firstTimestamp <= seriesA.firstTimestamp);
    const QMap<QString, double>& firstPrices = useBFirst ? seriesB.firstPrices : seriesA.firstPrices;
    const QString firstTimestamp = useBFirst ? seriesB.firstTimestamp : seriesA.firstTimestamp;
    if (firstPrices.size() != 5 || firstTimestamp.isEmpty()) {
        emit fetchError(QStringLiteral("The earliest modelled MTU does not contain all five Norwegian area prices."));
        return;
    }

    m_latestTelemetry.modPriceNO1 = firstPrices.value(QStringLiteral("NO1"));
    m_latestTelemetry.modPriceNO2 = firstPrices.value(QStringLiteral("NO2"));
    m_latestTelemetry.modPriceNO3 = firstPrices.value(QStringLiteral("NO3"));
    m_latestTelemetry.modPriceNO4 = firstPrices.value(QStringLiteral("NO4"));
    m_latestTelemetry.modPriceNO5 = firstPrices.value(QStringLiteral("NO5"));
    m_latestTelemetry.hasModelledPrices = true;
    m_latestTelemetry.modelledDeliveryTimeUtc = firstTimestamp;
    m_latestTelemetry.modelledDeliveryDayLocal = result.value(QStringLiteral("delivery_day_local")).toString();
    m_latestTelemetry.modelledForecastOriginUtc = result.value(QStringLiteral("forecast_origin_utc")).toString();
    m_latestTelemetry.modelledPriceSeriesA = seriesA.records;
    m_latestTelemetry.modelledPriceSeriesB = seriesB.records;
    m_latestTelemetry.activeScenario = scenarioId;

    const int receivedIntervals = qMax(seriesA.timestamps.size(), seriesB.timestamps.size());
    const int readyIntervals = result.value(QStringLiteral("ready_interval_count")).toInt(receivedIntervals);
    const int missingIntervals = result.value(QStringLiteral("coverage")).toObject()
        .value(QStringLiteral("missing_interval_count")).toInt();
    const QJsonObject bModel = result.value(QStringLiteral("models")).toObject()
        .value(QStringLiteral("B")).toObject();
    const QJsonArray bIntervals = bModel.value(QStringLiteral("intervals")).toArray();
    QString bindingText = QStringLiteral("No positive-dual JAO CNEC was reported in the solved B intervals.");
    double largestShadowPrice = 0.0;
    for (const QJsonValue& intervalValue : bIntervals) {
        const QJsonObject interval = intervalValue.toObject();
        const QJsonObject cnecSummary = interval.value(QStringLiteral("cnec_diagnostics")).toObject();
        const QJsonArray activeCnecs = cnecSummary.value(QStringLiteral("binding_cnecs")).toArray();
        for (const QJsonValue& cnecValue : activeCnecs) {
            const QJsonObject cnec = cnecValue.toObject();
            const double shadowPrice = cnec.value(QStringLiteral("shadow_price_eur_per_mw")).toDouble();
            if (std::isfinite(shadowPrice) && shadowPrice > largestShadowPrice) {
                largestShadowPrice = shadowPrice;
                const QString identifier = cnec.value(QStringLiteral("constraint_id")).toString();
                const QString name = cnec.value(QStringLiteral("cnec_name")).toString();
                const QString label = name.isEmpty() ? identifier : name;
                bindingText = QStringLiteral("JAO CNEC %1 · shadow value %2 EUR/MWh · %3")
                    .arg(label).arg(shadowPrice, 0, 'f', 2)
                    .arg(interval.value(QStringLiteral("delivery_start_utc")).toString());
            }
        }
    }
    // hydro_coupling_mode is reported per solved block, not on the model object.
    QString hydroMode = bModel.value(QStringLiteral("hydro_coupling_mode")).toString();
    if (hydroMode.isEmpty()) {
        const QJsonArray blocks = bModel.value(QStringLiteral("block_results")).toArray();
        if (!blocks.isEmpty())
            hydroMode = blocks.first().toObject().value(QStringLiteral("result")).toObject()
                .value(QStringLiteral("hydro_coupling_mode")).toString();
    }
    m_latestTelemetry.modelBasisExplanation = QStringLiteral(
        "Approach B is the primary multi-period LP; A fills gaps. Hydro coupling: %1.")
        .arg(hydroMode.isEmpty() ? QStringLiteral("not reported") : hydroMode);

    // Water values used by the LP and NVE reservoir filling (context only).
    static const QStringList areas = {QStringLiteral("NO1"), QStringLiteral("NO2"), QStringLiteral("NO3"),
                                      QStringLiteral("NO4"), QStringLiteral("NO5")};
    const QJsonObject waterValues = result.value(QStringLiteral("water_values")).toObject();
    const QString waterStatus = waterValues.value(QStringLiteral("status")).toString();
    if (waterStatus == QStringLiteral("APPLIED") || waterStatus == QStringLiteral("PARTIAL_FALLBACK_TO_FIXED")) {
        const QJsonObject values = waterValues.value(QStringLiteral("water_value_eur_mwh")).toObject();
        QStringList parts;
        for (const QString& area : areas) {
            const QJsonValue value = values.value(area);
            if (value.isDouble())
                parts << QStringLiteral("%1 %2").arg(area).arg(value.toDouble(), 0, 'f', 0);
        }
        const bool ladder = result.value(QStringLiteral("water_value_method")).toString() == QStringLiteral("market_ladder");
        m_latestTelemetry.modelBasisExplanation += (ladder
            ? QStringLiteral(" Water value ladder (quantiles of 7-day prices; median, EUR/MWh): %1.")
            : QStringLiteral(" Water value (market-implied, 7-day median, EUR/MWh): %1."))
            .arg(parts.join(QStringLiteral(" · ")));
    } else {
        m_latestTelemetry.modelBasisExplanation += QStringLiteral(" Water value: fixed (assets.yaml).");
    }
    const QJsonObject reservoir = result.value(QStringLiteral("hydro_inputs")).toObject()
        .value(QStringLiteral("reservoir")).toObject();
    QStringList reservoirParts;
    for (const QString& area : areas) {
        const QJsonObject entry = reservoir.value(area).toObject();
        if (entry.value(QStringLiteral("status")).toString() != QStringLiteral("OK"))
            continue;
        const QJsonValue deviation = entry.value(QStringLiteral("deviation_pp"));
        reservoirParts << (deviation.isDouble()
            ? QStringLiteral("%1 %2% (%3 pp)").arg(area)
                  .arg(entry.value(QStringLiteral("filling_pct")).toDouble(), 0, 'f', 0)
                  .arg(deviation.toDouble() >= 0 ? QStringLiteral("+%1").arg(deviation.toDouble(), 0, 'f', 0)
                                                 : QString::number(deviation.toDouble(), 'f', 0))
            : QStringLiteral("%1 %2%").arg(area)
                  .arg(entry.value(QStringLiteral("filling_pct")).toDouble(), 0, 'f', 0));
    }
    if (!reservoirParts.isEmpty())
        m_latestTelemetry.modelBasisExplanation += QStringLiteral(
            " Reservoir vs 20-y median (NVE, week %1): %2.")
            .arg(reservoir.value(QStringLiteral("NO1")).toObject().value(QStringLiteral("iso_week")).toInt())
            .arg(reservoirParts.join(QStringLiteral(" · ")));
    if (result.value(QStringLiteral("status")).toString() == QStringLiteral("SOLVED_WITH_NUMERICAL_VIOLATIONS")) {
        m_latestTelemetry.modelBasisExplanation += QStringLiteral(
            " ⚠ Some B blocks failed post-solve checks and were dropped (A=%1, B=%2 price records).")
            .arg(recordsA.size()).arg(recordsB.size());
    }
    m_latestTelemetry.bindingConstraint = bindingText;
    m_latestTelemetry.sourceStatus = QStringLiteral("Day-ahead forecast loaded: %1 received MTUs, %2 ready, %3 missing; A=%4 price records, B=%5 price records")
        .arg(receivedIntervals).arg(readyIntervals).arg(missingIntervals)
        .arg(seriesA.records.size()).arg(seriesB.records.size());
    m_latestTelemetry.lastUpdatedUtc = utcNow();
    emit telemetryReceived(m_latestTelemetry);
    qDebug().noquote() << "[cvxpy:day-ahead-prices] delivery_day=" << m_latestTelemetry.modelledDeliveryDayLocal
                       << "approach_A_records=" << seriesA.records.size()
                       << "approach_B_records=" << seriesB.records.size()
                       << "first_MTU_NO1-NO5=" << firstPrices;
}
